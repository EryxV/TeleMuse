"""Inline approval buttons (approve:<id> / deny:<id>) wired to approval-store.py.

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


MECH = _load("mech_ap_test", "bin/mechanical.py")
ASTORE = _load("astore_ap_test", "bin/approval-store.py")
I18N = _load("i18n_ap_test", "bin/i18n.py")
REACT = _load("react_ap_test", "bin/reactions.py")


class ApprovalButtonTests(unittest.TestCase):
    def _make_base(self, lang="fa"):
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-approve-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "queue").mkdir()
        (td / "state").mkdir()
        (td / "config.json").write_text(json.dumps({
            "bot_username": "TestBot",
            "language": lang,
            "security": {"owner_id": OWNER, "dm_only": True, "allowed_group_ids": []},
            "polling": {"allowed_updates": ["message", "callback_query"]},
        }), encoding="utf-8")
        return td

    def _create(self, base, action, summary, payload='{"ok":true}'):
        r = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/approval-store.py"),
             "--queue-dir", str(base / "queue"),
             "--config", str(base / "config.json"),
             "create", "--user-id", str(OWNER), "--chat-id", str(OWNER),
             "--bot-id", "TestBot", "--action", action,
             "--summary", summary, "--payload", payload],
            capture_output=True, text=True, check=True,
        )
        return json.loads(r.stdout)

    def test_low_risk_approve_deny_and_router_validation(self):
        base = self._make_base(lang="en")
        rec_ok = self._create(base, "archive_dead_letter", "Archive old dead letters")
        rec_deny = self._create(base, "remind", "Create reminder for 10:00")
        aid_ok = rec_ok["approval_id"]
        aid_deny = rec_deny["approval_id"]
        self.assertTrue(rec_ok["telegram_allowed"])

        # Router accepts valid ap_<hex> and rejects malformed approve:foo.
        reg = {"entries": {
            "tok_ap_valid_12345": {"chat_id": OWNER, "message_id": 1, "action": f"approve:{aid_ok}", "expires_at": 9999999999, "used_at": None},
            "tok_dn_valid_12345": {"chat_id": OWNER, "message_id": 2, "action": f"deny:{aid_deny}", "expires_at": 9999999999, "used_at": None},
            "tok_ap_bad___12345": {"chat_id": OWNER, "message_id": 3, "action": "approve:bad_id", "expires_at": 9999999999, "used_at": None},
        }}
        (base / "queue/callback-registry.json").write_text(json.dumps(reg), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(base),
             "--config", str(base / "config.json"), "--dry-run"],
            input=json.dumps([
                {"message_id": 1, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
                 "callback_id": "cb1", "callback_data": "cb1:tok_ap_valid_12345", "media_kind": "text"},
                {"message_id": 2, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
                 "callback_id": "cb2", "callback_data": "cb1:tok_dn_valid_12345", "media_kind": "text"},
                {"message_id": 3, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
                 "callback_id": "cb3", "callback_data": "cb1:tok_ap_bad___12345", "media_kind": "text"},
            ]), capture_output=True, text=True, check=True,
        )
        out = json.loads(r.stdout)
        self.assertEqual([(m["message_id"], m["mechanical_command"]) for m in out["mechanical"]],
                         [(1, "approve"), (2, "deny")])
        self.assertIn(REACT.choose_reaction({"mechanical_command": "approve"}), REACT.ALLOWED_REACTIONS)
        self.assertIn(REACT.choose_reaction({"mechanical_command": "deny"}), REACT.ALLOWED_REACTIONS)

        calls = []
        fake_run = lambda argv, timeout=30: (calls.append(list(argv)), (0, {"ok": True, "result": {"message_id": 50}}))[1]

        # Approve low-risk action via mechanical callback (English).
        rc, res = MECH.do_mechanical(argparse.Namespace(
            command="approve", chat_id=OWNER, message_id=1, tg_date=None,
            landed_at=1000, text="", callback_id="cb1", action=f"approve:{aid_ok}",
        ), base_dir=str(base), runner=fake_run)
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["approval_status"], "APPROVED")
        self.assertTrue(any("Approved:" in " ".join(c) for c in calls if "send-message" in c))

        # Re-pressing returns already_decided.
        calls.clear()
        rc2, res2 = MECH.do_mechanical(argparse.Namespace(
            command="approve", chat_id=OWNER, message_id=1, tg_date=None,
            landed_at=1001, text="", callback_id="cb1b", action=f"approve:{aid_ok}",
        ), base_dir=str(base), runner=fake_run)
        self.assertNotEqual(rc2, 0)
        self.assertEqual(res2["approval_status"], "APPROVED")

        # Verify & consume succeeds once, fails second time.
        rv = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/approval-store.py"),
             "--queue-dir", str(base / "queue"), "--config", str(base / "config.json"),
             "verify", "--approval-id", aid_ok, "--payload", '{"ok":true}',
             "--actor-id", str(OWNER), "--chat-id", str(OWNER), "--bot-id", "TestBot", "--consume"],
            capture_output=True, text=True,
        )
        self.assertEqual(rv.returncode, 0, rv.stdout)
        rv2 = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/approval-store.py"),
             "--queue-dir", str(base / "queue"), "--config", str(base / "config.json"),
             "verify", "--approval-id", aid_ok, "--payload", '{"ok":true}',
             "--actor-id", str(OWNER), "--chat-id", str(OWNER), "--bot-id", "TestBot", "--consume"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(rv2.returncode, 0)

        # Deny works cleanly.
        rc_d, res_d = MECH.do_mechanical(argparse.Namespace(
            command="deny", chat_id=OWNER, message_id=2, tg_date=None,
            landed_at=1002, text="", callback_id="cb2", action=f"deny:{aid_deny}",
        ), base_dir=str(base), runner=fake_run)
        self.assertEqual(rc_d, 0, res_d)
        self.assertEqual(res_d["approval_status"], "DENIED")

    def test_high_risk_and_platform_actions_refused_on_telegram_approve(self):
        base = self._make_base(lang="fa")
        for action, summary in (
            ("terminal", "Run apt update on server"),
            ("modify_config", "Change config.json"),
            ("pay", "Purchase subscription"),
            ("delete", "حذف فایل‌های سرور"),
        ):
            rec = self._create(base, action, summary)
            self.assertFalse(rec["telegram_allowed"])
            calls = []
            fake_run = lambda argv, timeout=30: (calls.append(list(argv)), (0, {"ok": True, "result": {"message_id": 60}}))[1]
            rc, res = MECH.do_mechanical(argparse.Namespace(
                command="approve", chat_id=OWNER, message_id=10, tg_date=None,
                landed_at=1000, text="", callback_id="cb_hr", action=f"approve:{rec['approval_id']}",
            ), base_dir=str(base), runner=fake_run)
            self.assertNotEqual(rc, 0)
            self.assertEqual(res["approval_status"], "platform_or_high_risk_requires_app")
            self.assertTrue(any("اپ میوز" in " ".join(c) for c in calls if "send-message" in c))

        # Denying a high-risk action from Telegram IS allowed (strictly safe).
        rec_del = self._create(base, "delete", "Delete temp backup")
        fake_run = lambda argv, timeout=30: (0, {"ok": True, "result": {"message_id": 61}})
        rc_d, res_d = MECH.do_mechanical(argparse.Namespace(
            command="deny", chat_id=OWNER, message_id=11, tg_date=None,
            landed_at=1001, text="", callback_id="cb_d", action=f"deny:{rec_del['approval_id']}",
        ), base_dir=str(base), runner=fake_run)
        self.assertEqual(rc_d, 0, res_d)
        self.assertEqual(res_d["approval_status"], "DENIED")

    def test_symlink_lock_refused(self):
        base = self._make_base()
        victim = base / "victim"
        victim.write_text("safe", encoding="utf-8")
        os.symlink(victim, base / "queue/.approvals.lock")
        with self.assertRaises(OSError):
            with ASTORE._lock(str(base / "queue")):
                pass
        self.assertEqual(victim.read_text(encoding="utf-8"), "safe")


if __name__ == "__main__":
    unittest.main()
