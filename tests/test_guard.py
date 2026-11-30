#!/usr/bin/env python3
"""boxd guard dog: drive checks, the restart, the cool-down, and how the last run ended, with a
faked clock, uptime, drive and restart.

Run:  python3 tests/test_guard.py
"""
import importlib.util, json, os, tempfile, threading, unittest

TMP = tempfile.mkdtemp()
os.environ["BOXD_STATE"] = TMP
spec = importlib.util.spec_from_file_location("boxd", os.path.join(os.path.dirname(__file__), "..", "files", "boxd", "boxd.py"))
boxd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boxd)
boxd.GUARD_HANG = 0.2


class Box:
    """A fake clock and uptime that move together, and a guard whose files live in a temp folder."""

    def __init__(self, boot="boot-1", up=3600, rsts=0x1020, d=None):
        self.d = d or tempfile.mkdtemp()
        self.t, self.up, self.restarts = 1_000_000.0, up, 0
        self.g = self.guard(boot, rsts)

    def guard(self, boot, rsts=0x1020):
        f = lambda n: os.path.join(self.d, n)
        return boxd.Guard(now=lambda: self.t, uptime=lambda: self.up, boot_id=boot, restart=self.restart,
                          reset_status=lambda: rsts, alive=f("alive.json"), trigger=f("trigger.json"),
                          history=f("history.json"), log_file=f("log/guard.log"))

    def restart(self):
        self.restarts += 1

    def ticks(self, n, broken=None):
        for _ in range(n):
            if broken:
                self.g.check = broken
            self.g.tick()
            self.t += 15
            self.up += 15

    def log(self):
        with open(os.path.join(self.d, "log/guard.log")) as f:
            return f.read()


EIO = lambda: (False, "Input/output error")


class GuardTests(unittest.TestCase):
    def test_healthy_drive_never_restarts(self):
        b = Box()
        b.g.start()
        b.ticks(20)
        self.assertEqual(b.restarts, 0)
        with open(os.path.join(b.d, "alive.json")) as f:
            self.assertEqual(json.load(f)["boot"], "boot-1")

    def test_dead_drive_restarts_after_two_minutes(self):
        b = Box()
        b.g.start()
        b.ticks(8, EIO)                         # 8 checks = 105 s of failing
        self.assertEqual(b.restarts, 0)
        b.ticks(1, EIO)                         # 120 s
        self.assertEqual(b.restarts, 1)
        b.ticks(5, EIO)                         # only once
        self.assertEqual(b.restarts, 1)
        with open(os.path.join(b.d, "trigger.json")) as f:
            self.assertIn("Input/output", json.load(f)["why"])

    def test_a_short_glitch_is_forgiven(self):
        b = Box()
        b.g.start()
        b.ticks(4, EIO)
        b.g.check = lambda: (True, "")
        b.ticks(1)
        b.ticks(6, EIO)
        self.assertEqual(b.restarts, 0)
        self.assertIn("answers again after 4 failed check(s)", b.log())

    def test_a_hung_write_counts_as_failed(self):
        b = Box()
        b.g.start()
        stuck = threading.Event()
        b.ticks(10, lambda: (stuck.wait(), (True, ""))[1])
        self.assertEqual(b.restarts, 1)
        self.assertIn("no answer", b.log())
        stuck.set()

    def test_a_full_drive_is_not_broken(self):
        b = Box()
        b.g.start()
        real = b.g.save

        def full(path, obj, sync=False):
            if path == b.g.alive:
                def w():
                    raise OSError(28, "No space left on device")
                return w
            return real(path, obj, sync)
        b.g.save = full
        b.ticks(12)
        self.assertEqual(b.restarts, 0)

    def test_cool_down_waits_for_uptime(self):
        b = Box(up=60)                          # just started
        b.g.start()
        b.ticks(10, EIO)
        self.assertEqual(b.restarts, 0)
        self.assertIn("cool-down", b.log())
        b.ticks(12, EIO)                        # past 5 minutes up
        self.assertEqual(b.restarts, 1)

    def test_cool_down_grows_with_restarts(self):
        b = Box(up=11 * 60)
        b.g.history = [{"t": b.t - 3600 * i, "kind": "guard", "text": ""} for i in (1, 2)]   # 2 in 12 h: 30 min
        b.ticks(20, EIO)
        self.assertEqual(b.restarts, 0)
        b.up = 31 * 60
        b.ticks(1, EIO)
        self.assertEqual(b.restarts, 1)
        b.g.history.append({"t": b.t - 13 * 3600, "kind": "guard", "text": ""})          # older than 12 h: not counted
        self.assertEqual(b.g.recent(), 2)

    def test_warning_after_more_than_two_in_12_hours(self):
        b = Box()
        b.g.history = [{"t": b.t - 3600 * i, "kind": k, "text": ""} for i, k in ((1, "guard"), (2, "self"), (3, "power"))]
        self.assertFalse(b.g.status()["warn"])  # a power cut isn't the guard's
        b.g.history.append({"t": b.t - 60, "kind": "self", "text": ""})
        s = b.g.status()
        self.assertTrue(s["warn"])
        self.assertEqual(s["restarts_12h"], 3)

    def ended(self, how, rsts=0x1020):
        """Run boot-1, end it 'how', then start boot-2: the event it records."""
        b = Box()
        b.g.start()
        b.ticks(2)
        if how == "clean":
            b.g.stop()
        elif how == "guard":
            b.ticks(10, EIO)
        b.g = b.guard("boot-2", rsts)
        b.g.start()
        return b, b.g.history

    def test_clean_stop_records_nothing(self):
        self.assertEqual(self.ended("clean")[1], [])

    def test_guard_restart_is_recorded(self):
        b, h = self.ended("guard")
        self.assertEqual(h[-1]["kind"], "guard")
        self.assertFalse(os.path.exists(os.path.join(b.d, "trigger.json")))

    def test_restart_without_record_is_self(self):
        self.assertEqual(self.ended("crash", rsts=0x1020)[1][-1]["kind"], "self")

    def test_power_on_reset_is_a_power_cut(self):
        self.assertEqual(self.ended("crash", rsts=0x1000)[1][-1]["kind"], "power")

    def test_boxd_restart_in_same_boot_records_nothing(self):
        b = Box()
        b.g.start()
        b.ticks(2)
        b.g = b.guard("boot-1")
        b.g.start()
        self.assertEqual(b.g.history, [])

    def test_history_survives(self):
        b, _ = self.ended("guard")
        g = b.guard("boot-3")
        g.start()                               # boot-2 never stopped cleanly either: 2 events
        self.assertEqual([e["kind"] for e in g.history], ["guard", "self"])
        self.assertEqual(g.report()["events"][0]["kind"], "self")


if __name__ == "__main__":
    unittest.main()
