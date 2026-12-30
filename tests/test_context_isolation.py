import importlib.util, json, os, unittest
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

class ContextIsolation(unittest.TestCase):
    def test_prompt_has_isolation_rule(self):
        with open(os.path.join(BASE, "hooks/telegram-bridge.template.json"), encoding="utf-8") as fh:
            d = json.load(fh)
        p = d["prompt"]
        # Shared memory connected, isolation retained: worker knows
        # main-chat memory and applies it when relevant, but never
        # drags in unrelated topics/permissions spontaneously.
        self.assertIn("حافظه مشترک", p)
        self.assertIn("shared_memory", p)
        self.assertIn("memory_bridge.py remember", p)
        self.assertIn("مجوزها و دسترسی‌های سیستمی", p)
        self.assertIn("فقط اگر مالک در همین پیام تلگرام صریحاً", p)
        self.assertIn("بحث مجوزها را تکرار نکن", p)
    def test_old_permission_turn_outside_window_excluded(self):
        bc = load("batch_context", os.path.join(BASE, "bin/batch_context.py"))
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "state")); os.makedirs(os.path.join(td, "queue"))
            with open(os.path.join(td, "config.json"), "w", encoding="utf-8") as fh:
                json.dump({"security": {"owner_id": 42}}, fh)
            turns = [{"role": "user", "text": "چه مجوزهایی بهت دادم؟", "message_id": 1}] + [
                {"role": "user", "text": f"پیام {i}", "message_id": i + 2} for i in range(10)]
            with open(os.path.join(td, "state/42.json"), "w", encoding="utf-8") as fh:
                json.dump({"recent_turns": turns, "handled_message_ids": []}, fh)
            ctx = bc.build_context(td, 42, limit=8)
            texts = [t["text"] for t in ctx["recent_turns"]]
            self.assertEqual(len(texts), 8)
            self.assertNotIn("چه مجوزهایی بهت دادم؟", texts)
    def test_lease_loop_present(self):
        with open(os.path.join(BASE, "hooks/telegram-bridge.template.sh"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("LEASE_SECS", src)
        self.assertIn("lease_secs", src)
        self.assertIn("touch_heartbeat 0", src)  # liveness at poll start

if __name__ == "__main__":
    unittest.main()
