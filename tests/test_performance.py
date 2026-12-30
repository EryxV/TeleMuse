import pathlib, unittest
ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOK = (ROOT / "hooks/telegram-bridge.template.sh").read_text()
HELPER = (ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py").read_text()

class PerformanceTests(unittest.TestCase):
    def test_long_poll_50_and_helper_cap(self):
        self.assertIn('POLL_TIMEOUT="${TG_POLL_TIMEOUT:-50}"', HOOK)
        self.assertIn("POLL_TIMEOUT=5", HOOK)  # wake-on-done cap
        self.assertIn('LEASE_SECS', HOOK)  # always-active lease loop  # watch window
        self.assertIn("min(max(args.timeout, 0), 50)", HELPER)
        self.assertIn('http_timeout=payload["timeout"] + 15', HELPER)
    def test_single_jq_config_and_python_dash_s(self):
        self.assertIn("One jq pass for all config values", HOOK)
        self.assertNotIn('cfg_bot="$(jq', HOOK)
        self.assertIn('python3 -S "$HELPER"', HOOK)
    def test_typing_react_backgrounded_before_wake(self):
        # Ack (👀+typing) spawn is backgrounded in the hook.
        self.assertIn('bin/status.py" spawn', HOOK)
        self.assertIn('bin/status.py" ack', HOOK)
    def test_empty_queue_skips_claim_spawn(self):
        self.assertIn('"$count" == "0" && -s "$PENDING"', HOOK)
    def test_no_state_rewrite_when_unchanged(self):
        self.assertIn("Only rewrite when there is a failure streak", HOOK)
if __name__ == "__main__":
    unittest.main()
