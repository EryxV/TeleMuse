import json, os, subprocess, tempfile, time, unittest
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
class Watchdog(unittest.TestCase):
    def run_wd(self, age, beat_age=None):
        d = tempfile.mkdtemp()
        hb = {"ts": int(time.time()) - age}
        if beat_age is not None:
            hb["beat_at"] = int(time.time()) - beat_age
        with open(os.path.join(d, "heartbeat.json"), "w") as f:
            json.dump(hb, f)
        env = dict(os.environ, TELEGRAM_BRIDGE_QUEUE_DIR=d)
        return subprocess.run(["bash", os.path.join(BASE, "bin/watchdog.sh")],
                              capture_output=True, text=True, env=env)
    def test_fresh_ok(self):
        r = self.run_wd(10); self.assertEqual(r.returncode, 0); self.assertIn("OK", r.stdout)
    def test_sleep_gap_stale(self):
        r = self.run_wd(1171); self.assertEqual(r.returncode, 1); self.assertIn("STALE", r.stdout)
    def test_fresh_beat_at_stale_ts_ok(self):
        # Poll in progress: last_ok old, beat_at fresh -> alive, no false STALE.
        r = self.run_wd(300, beat_age=10); self.assertEqual(r.returncode, 0)
    def test_both_stale_over_90(self):
        r = self.run_wd(200, beat_age=95); self.assertEqual(r.returncode, 1)
    def test_health_mentions_watchdog(self):
        with open(os.path.join(BASE, "bin/i18n.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("واچ‌داگ هر ۲ دقیقه", src)
        self.assertIn("lease نه‌دقیقه‌ای", src)
        self.assertIn("2-minute watchdog", src)
        self.assertIn("9-minute lease loop", src)
    def test_paused_and_recovery_tracking(self):
        d = tempfile.mkdtemp()
        env = dict(os.environ, TELEGRAM_BRIDGE_QUEUE_DIR=d)
        # Paused via bridge.stop -> exit 0 with PAUSED instead of false STALE.
        open(os.path.join(d, "bridge.stop"), "w").close()
        r_p = subprocess.run(["bash", os.path.join(BASE, "bin/watchdog.sh")],
                             capture_output=True, text=True, env=env)
        self.assertEqual(r_p.returncode, 0)
        self.assertIn("PAUSED", r_p.stdout)
        os.remove(os.path.join(d, "bridge.stop"))
        # Stale with pending queue -> prints queue counts and records last_gap_s.
        with open(os.path.join(d, "heartbeat.json"), "w") as f:
            json.dump({"ts": int(time.time()) - 500}, f)
        with open(os.path.join(d, "pending.json"), "w") as f:
            json.dump([{"batch_id": "b1", "status": "PENDING"}], f)
        r_s = subprocess.run(["bash", os.path.join(BASE, "bin/watchdog.sh")],
                             capture_output=True, text=True, env=env)
        self.assertEqual(r_s.returncode, 1)
        self.assertIn("STALE", r_s.stdout)
        self.assertIn("queued=1", r_s.stdout)
        # Fresh heartbeat -> RECOVERED and recovery_count == 1.
        with open(os.path.join(d, "heartbeat.json"), "w") as f:
            json.dump({"ts": int(time.time()) - 5}, f)
        r_r = subprocess.run(["bash", os.path.join(BASE, "bin/watchdog.sh")],
                             capture_output=True, text=True, env=env)
        self.assertEqual(r_r.returncode, 0)
        self.assertIn("RECOVERED", r_r.stdout)
        with open(os.path.join(d, "watchdog-state.json"), encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["recovery_count"], 1)
        self.assertGreaterEqual(st["last_gap_s"], 490)
if __name__ == "__main__":
    unittest.main()
