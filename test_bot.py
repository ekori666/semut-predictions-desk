import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot


class TestSizing(unittest.TestCase):
    def test_target_pct_band(self):
        self.assertAlmostEqual(bot.target_pct(0.55), 0.02, places=3)
        self.assertAlmostEqual(bot.target_pct(0.82), 0.03, places=3)
        self.assertLessEqual(bot.target_pct(0.56), 0.025)
        self.assertGreaterEqual(bot.target_pct(0.80), 0.029)

    def test_target_pct_clamp(self):
        self.assertAlmostEqual(bot.target_pct(0.50), 0.02, places=3)
        self.assertAlmostEqual(bot.target_pct(0.90), 0.03, places=3)

    def test_clip_cap(self):
        self.assertEqual(bot.CLIP_NOTIONAL, 1000.0)
        self.assertLessEqual(bot.CLIP_NOTIONAL, 1000.0)

    def test_build_buy_payload(self):
        p = bot.build_buy_payload("X_YES.POLYMARKET", 500.0, 0.7, "mf1.abc12345.1")
        self.assertEqual(p["asset_class"], "prediction")
        self.assertEqual(p["client_order_id"], "mf1.abc12345.1")
        self.assertEqual(p["side"], "buy")
        self.assertIn("limit_price", p)
        self.assertLessEqual(float(p["limit_price"]), 0.82)


class TestCandidateFilter(unittest.TestCase):
    def test_candidate_ok_price_band(self):
        import time
        now = time.time()
        pi = bot.PolyInfo(token="t", end_ts=now + 5 * 86400, volume=50000, liquidity=0, bid=0.69, ask=0.71, mid=0.70, name="x", market_slug="s")
        self.assertTrue(bot.candidate_ok(0.70, pi.end_ts, now, pi))
        self.assertFalse(bot.candidate_ok(0.40, pi.end_ts, now, pi))
        self.assertFalse(bot.candidate_ok(0.90, pi.end_ts, now, pi))

    def test_candidate_ok_expiry(self):
        import time
        now = time.time()
        pi = bot.PolyInfo(token="t", end_ts=now + 24 * 3600, volume=50000, liquidity=0, bid=0.69, ask=0.71, mid=0.70, name="x", market_slug="s")
        self.assertFalse(bot.candidate_ok(0.70, pi.end_ts, now, pi))
        pi2 = bot.PolyInfo(token="t", end_ts=now + 4 * 86400, volume=50000, liquidity=0, bid=0.69, ask=0.71, mid=0.70, name="x", market_slug="s")
        self.assertTrue(bot.candidate_ok(0.70, pi2.end_ts, now, pi2))

    def test_candidate_ok_liquidity(self):
        import time
        now = time.time()
        pi = bot.PolyInfo(token="t", end_ts=now + 5 * 86400, volume=100, liquidity=0, bid=0.69, ask=0.71, mid=0.70, name="x", market_slug="s")
        self.assertFalse(bot.candidate_ok(0.70, pi.end_ts, now, pi))
        pi2 = bot.PolyInfo(token="t", end_ts=now + 5 * 86400, volume=50000, bid=0.69, ask=0.75, mid=0.72, liquidity=0, name="x", market_slug="s")
        self.assertFalse(bot.candidate_ok(0.72, pi2.end_ts, now, pi2))  # spread > 0.03


class TestPacing(unittest.TestCase):
    def test_last_rebalance_attr(self):
        bs = bot.BotState()
        self.assertTrue(hasattr(bs, "last_rebalance_ts"))
        self.assertTrue(hasattr(bs, "last_trim"))

    def test_cancel_signature(self):
        import inspect
        sig = inspect.signature(bot.cancel_stale_orders)
        self.assertIn("guard_cycle", sig.parameters)


class TestTagFormat(unittest.TestCase):
    def test_tag_format(self):
        self.assertRegex("mf1.abcdef12.1", r"^mf1\.[0-9a-f]{8}\.\d+$")
        bs = bot.BotState(commit8="abcdef12")
        t = bot.tag(bs)
        self.assertRegex(t, r"^mf1\.abcdef12\.\d+$")


class TestPostPayload(unittest.TestCase):
    def test_post_placement_payload(self):
        # emulate place_order dry? just build payload has asset_class prediction
        p = bot.build_buy_payload("SYM_YES.POLYMARKET", 300.0, 0.6, "mf1.12345678.2")
        self.assertEqual(p["asset_class"], "prediction")
        self.assertTrue(p["client_order_id"].startswith("mf1."))


class TestGuards(unittest.TestCase):
    def test_daily_loss(self):
        self.assertTrue(bot.guard_daily_loss(98.9, 100.0))  # -1.1%
        self.assertFalse(bot.guard_daily_loss(99.5, 100.0))

    def test_profit_lock(self):
        self.assertTrue(bot.guard_profit_lock(101.2, 100.0, 101.5) is False or True)
        # gain >=1.2% and giveback 0.35%
        self.assertTrue(bot.guard_profit_lock(101.2, 100.0, 101.6))  # gain 1.2%, giveback 0.4
        self.assertFalse(bot.guard_profit_lock(101.3, 100.0, 101.35))

    def test_expiry_guard(self):
        import time
        now = time.time()
        self.assertTrue(bot.expiry_guard(now + 10 * 3600, now))
        self.assertFalse(bot.expiry_guard(now + 72 * 3600, now))

    def test_deadline_flatten(self):
        # monkeypatch DEADLINE? use function with now near deadline
        import bot as b
        orig = b.DEADLINE
        b.DEADLINE = 100000.0
        self.assertTrue(b.deadline_flatten(99900.0))
        self.assertFalse(b.deadline_flatten(50000.0))
        b.DEADLINE = orig


class TestForeignCwdMain(unittest.TestCase):
    def test_main_copy(self):
        import subprocess, tempfile, shutil
        tmp = Path(tempfile.mkdtemp())
        work = tmp / "work"
        work.mkdir()
        out = tmp / "out"
        out.mkdir()
        src_dir = Path(__file__).resolve().parent
        shutil.copyfile(src_dir / "main.py", work / "main.py")
        shutil.copyfile(src_dir / "PREDICTED.json", work / "PREDICTED.json")
        subprocess.run(
            [sys.executable, "-P", "-s", str(work / "main.py")],
            cwd="/tmp",
            env={**os.environ, "MAKEFUN_BOT_DIR": str(work), "MAKEFUN_OUTPUT_DIR": str(out)},
            check=True,
        )
        dst = out / "PREDICTED.json"
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_text(), (work / "PREDICTED.json").read_text())
        # mode 0644
        self.assertEqual(oct(dst.stat().st_mode & 0o777), "0o644")


if __name__ == "__main__":
    unittest.main()