"""Bilingual (Persian / English) i18n, /start picker, and /lang switching tests.

Offline only: temp dirs, no network or credentials.
"""
import argparse
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str((ROOT / rel).parent))
    spec.loader.exec_module(mod)
    return mod


I18N = _load("i18n_test", "bin/i18n.py")
MECH = _load("mech_i18n_test", "bin/mechanical.py")
CTX = _load("ctx_i18n_test", "bin/batch_context.py")
REACT = _load("react_i18n_test", "bin/reactions.py")


class BilingualI18nTests(unittest.TestCase):
    def _make_base(self, cfg_lang=None):
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-i18n-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "queue").mkdir()
        (td / "state").mkdir()
        cfg = {
            "bot_username": "TestBot",
            "security": {"owner_id": OWNER, "dm_only": True, "allowed_group_ids": []},
            "polling": {"allowed_updates": ["message", "callback_query"]},
        }
        if cfg_lang is not None:
            cfg["language"] = cfg_lang
        (td / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        return td

    def _route(self, base, msgs):
        r = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(base),
             "--config", str(base / "config.json"), "--now", "2000", "--dry-run"],
            input=json.dumps(msgs), capture_output=True, text=True, check=True,
        )
        return json.loads(r.stdout)

    def test_prefs_store_0600_fallback_and_symlink_refusal(self):
        base = self._make_base()
        self.assertIsNone(I18N.get_lang_state(str(base)))
        self.assertEqual(I18N.get_lang(str(base)), "fa")

        # config.json fallback
        base_en = self._make_base(cfg_lang="en")
        self.assertEqual(I18N.get_lang_state(str(base_en)), "en")

        # prefs.json overrides config.json and enforces mode 0600
        self.assertEqual(I18N.set_lang(str(base_en), "fa"), "fa")
        prefs = base_en / "state/prefs.json"
        self.assertEqual(oct(os.stat(prefs).st_mode & 0o777), "0o600")
        self.assertEqual(I18N.get_lang_state(str(base_en)), "fa")

        # Unsupported language rejected
        with self.assertRaises(ValueError):
            I18N.set_lang(str(base), "fr")

        # Symlink prefs file refused without touching target
        base_sym = self._make_base()
        target = base_sym / "victim.json"
        target.write_text('{"keep":true}', encoding="utf-8")
        os.symlink(target, base_sym / "state/prefs.json")
        with self.assertRaises(OSError):
            I18N.set_lang(str(base_sym), "en")
        self.assertEqual(target.read_text(encoding="utf-8"), '{"keep":true}')

    def test_router_routes_start_lang_and_validates_lang_callback(self):
        base = self._make_base()
        reg = {
            "entries": {
                "tok_valid_en_123456": {
                    "chat_id": OWNER, "message_id": 10, "action": "lang:en",
                    "expires_at": 9999, "used_at": None,
                },
                "tok_invalid_fr_1234": {
                    "chat_id": OWNER, "message_id": 11, "action": "lang:fr",
                    "expires_at": 9999, "used_at": None,
                },
            }
        }
        (base / "queue/callback-registry.json").write_text(json.dumps(reg), encoding="utf-8")
        msgs = [
            {"message_id": 1, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "/start", "media_kind": "text", "tg_date": 1999},
            {"message_id": 2, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "/lang", "media_kind": "text", "tg_date": 1999},
            {"message_id": 3, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "/lang en", "media_kind": "text", "tg_date": 1999},
            {"message_id": 4, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "/lang@TestBot فارسی", "media_kind": "text", "tg_date": 1999},
            {"message_id": 10, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "callback_id": "cb_ok", "callback_data": "cb1:tok_valid_en_123456",
             "media_kind": "text"},
            {"message_id": 11, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "callback_id": "cb_bad", "callback_data": "cb1:tok_invalid_fr_1234",
             "media_kind": "text"},
        ]
        out = self._route(base, msgs)
        mech = [(m["message_id"], m["mechanical_command"]) for m in out["mechanical"]]
        self.assertEqual(mech, [(1, "start"), (2, "lang"), (3, "lang"), (4, "lang"), (10, "lang")])
        # lang:fr callback must NOT become mechanical; it is invalid and wakes nothing unexpected.
        self.assertNotIn(11, [m["message_id"] for m in out["mechanical"]])
        self.assertIn(REACT.choose_reaction({"mechanical_command": "start"}), REACT.ALLOWED_REACTIONS)
        self.assertIn(REACT.choose_reaction({"mechanical_command": "lang"}), REACT.ALLOWED_REACTIONS)

    def test_start_prompts_picker_and_lang_switches_end_to_end(self):
        base = self._make_base()
        calls = []

        def fake_run(argv, timeout=30):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 99}}

        # /start when unset shows bilingual welcome + inline lang buttons
        args_start = argparse.Namespace(
            command="start", chat_id=OWNER, message_id=1, tg_date=1999,
            landed_at=2000, text="/start", callback_id=None, action="",
        )
        rc, out = MECH.do_mechanical(args_start, base_dir=str(base), runner=fake_run)
        self.assertEqual(rc, 0, out)
        send_cmd = [c for c in calls if "send-message" in c][0]
        self.assertIn("--buttons-json", send_cmd)
        self.assertIn("lang:fa", " ".join(send_cmd))
        self.assertIn("lang:en", " ".join(send_cmd))
        self.assertIn("Welcome to TeleMuse", " ".join(send_cmd))
        self.assertIn("خوش آمدی", " ".join(send_cmd))

        # /lang en switches language, syncs menu, replies in English
        calls.clear()
        args_en = argparse.Namespace(
            command="lang", chat_id=OWNER, message_id=2, tg_date=1999,
            landed_at=2000, text="/lang en", callback_id=None, action="",
        )
        rc, out = MECH.do_mechanical(args_en, base_dir=str(base), runner=fake_run)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.get("language"), "en")
        self.assertEqual(I18N.get_lang_state(str(base)), "en")
        self.assertTrue(any("set-commands" in c and "--lang" in c and "en" in c for c in calls))
        send_en = [c for c in calls if "send-message" in c][0]
        self.assertIn("Language set to", " ".join(send_en))

        # Callback lang:fa switches back, answers toast, removes keyboard, replies in Persian
        calls.clear()
        args_cb = argparse.Namespace(
            command="lang", chat_id=OWNER, message_id=3, tg_date=None,
            landed_at=2000, text="", callback_id="cb123", action="lang:fa",
        )
        rc, out = MECH.do_mechanical(args_cb, base_dir=str(base), runner=fake_run)
        self.assertEqual(rc, 0, out)
        self.assertEqual(I18N.get_lang_state(str(base)), "fa")
        self.assertTrue(any("answer-callback" in c for c in calls))
        self.assertTrue(any("remove-keyboard" in c for c in calls))
        self.assertTrue(any("set-commands" in c and "fa" in c for c in calls))
        send_fa = [c for c in calls if "send-message" in c][0]
        self.assertIn("فارسی", " ".join(send_fa))

    def test_all_mechanical_outputs_parallel_in_fa_and_en(self):
        base = self._make_base()
        runner = lambda *a, **kw: (0, None)
        for cmd in ("ping", "status", "health", "help", "stop", "decline_system", "lang", "start"):
            fa_txt = MECH.build_text(cmd, str(base), tg_date=1998, now=2000, chat_id=OWNER, runner=runner, lang="fa")
            en_txt = MECH.build_text(cmd, str(base), tg_date=1998, now=2000, chat_id=OWNER, runner=runner, lang="en")
            self.assertTrue(fa_txt.strip())
            self.assertTrue(en_txt.strip())
            self.assertNotEqual(fa_txt, en_txt)
        en_ping = MECH.build_text("ping", str(base), tg_date=1998, now=2000, chat_id=OWNER, runner=runner, lang="en")
        self.assertIn("Pong!", en_ping)
        en_dec = MECH.build_text("decline_system", str(base), runner=runner, lang="en")
        self.assertIn("Muse app", en_dec)

    def test_batch_context_embeds_response_language(self):
        base = self._make_base()
        ctx_unset = CTX.build_context(str(base), OWNER)
        self.assertFalse(ctx_unset["language_configured"])
        self.assertEqual(ctx_unset["response_language"], "fa")
        I18N.set_lang(str(base), "en")
        ctx_en = CTX.build_context(str(base), OWNER)
        self.assertTrue(ctx_en["language_configured"])
        self.assertEqual(ctx_en["response_language"], "en")

    def test_msg_keys_strict_parity_between_fa_and_en(self):
        self.assertEqual(set(I18N.MSG["fa"].keys()), set(I18N.MSG["en"].keys()))
        self.assertEqual(
            [c["command"] for c in I18N.bot_commands("fa")],
            [c["command"] for c in I18N.bot_commands("en")],
        )


if __name__ == "__main__":
    unittest.main()
