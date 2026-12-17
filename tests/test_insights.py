"""Forecasts, alerts, session hints, top prompts, feed health and CSV export."""
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import alerts  # noqa: E402
import config as config_mod  # noqa: E402
import insights  # noqa: E402
import server  # noqa: E402


class FakeNotifier:
    method = "fake"

    def __init__(self):
        self.sent = []

    def send(self, title, message, wait=False):
        self.sent.append((title, message))
        return {"ok": True, "method": "fake"}


def req(rid, sid, ts, account="work", prompt="p1", inp=100, out=50, cr=1000, cw=0, cost=0.01):
    return {"request_id": rid, "session_id": sid, "ts": ts, "model": "claude-opus-5-5",
            "input_tokens": inp, "output_tokens": out, "cache_read_tokens": cr,
            "cache_creation_tokens": cw, "cost_usd": cost, "duration_ms": 900,
            "prompt_id": prompt, "query_source": None, "agent_name": None, "account": account,
            "strong": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = server.Store(str(Path(self.tmp.name) / "t.db"))
        self.config = config_mod.Config(Path(self.tmp.name) / "config.json")
        self.now = time.time()

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def limits(self, account, points, resets, window="five_hour"):
        """points: [(seconds_ago, pct)]"""
        with self.store.lock:
            for ago, pct in points:
                self.store.db.execute(
                    f"INSERT INTO limits (ts, account, {window}_pct, {window}_resets) VALUES (?,?,?,?)",
                    (self.now - ago, account, pct, resets))
            self.store.db.commit()


class ForecastTest(Base):
    def test_fit(self):
        # +6% every 10 minutes = 36%/h; 70% now, so 30% left takes 50 minutes
        pts = [(self.now - 1800 + i * 600, 52 + i * 6) for i in range(4)]
        f = insights.forecast_from(pts, self.now, resets_at=self.now + 2 * 3600)
        self.assertAlmostEqual(f["rate_per_hour"], 36, places=1)
        self.assertEqual(f["minutes"], 50)
        self.assertTrue(f["before_reset"])
        # the same pace with a reset in 30 minutes: the window resets first
        f = insights.forecast_from(pts, self.now, resets_at=self.now + 1800)
        self.assertFalse(f["before_reset"])

    def test_flat_short_and_full(self):
        flat = [(self.now - 1800, 40), (self.now - 900, 40.2), (self.now, 40.1)]
        self.assertIsNone(insights.forecast_from(flat, self.now)["eta"])
        self.assertIsNone(insights.forecast_from([(self.now - 60, 10), (self.now, 12)], self.now))
        self.assertIsNone(insights.forecast_from([(self.now, 10)], self.now))
        full = insights.forecast_from([(self.now - 900, 90), (self.now, 100)], self.now)
        self.assertEqual(full["minutes"], 0)

    def test_from_store_ignores_old_windows(self):
        resets = self.now + 3600
        self.limits("work", [(3000, 40), (1800, 55), (600, 70)], resets)
        self.limits("work", [(7000, 99)], self.now - 3000)  # last window, out of the lookback anyway
        f = insights.forecast(self.store, "work", "five_hour", self.now)
        self.assertTrue(f["before_reset"])
        self.assertAlmostEqual(f["resets_at"], resets)
        self.assertIsNone(insights.forecast(self.store, "nobody", "five_hour", self.now))

    def test_latest_limits_keeps_each_window(self):
        # a sample with only the 7-day window must not hide the newest 5-hour value
        self.limits("work", [(600, 60)], self.now + 3600)
        self.limits("work", [(60, 30)], self.now + 86400, window="seven_day")
        l = self.store.latest_limits()["work"]
        self.assertEqual(l["five_hour_pct"], 60)
        self.assertEqual(l["seven_day_pct"], 30)
        self.assertAlmostEqual(l["five_hour_ts"], self.now - 600, delta=1)
        self.assertAlmostEqual(l["seven_day_ts"], self.now - 60, delta=1)
        # every account keeps its own newest value, not just the one that reported last
        self.limits("home", [(7200, 41)], self.now + 1800)
        self.limits("home", [(7300, 12)], self.now + 99999, window="seven_day")
        both = self.store.latest_limits()
        self.assertEqual((both["work"]["five_hour_pct"], both["home"]["five_hour_pct"]), (60, 41))
        self.assertEqual(both["home"]["seven_day_pct"], 12)
        self.assertEqual(self.store.latest_limits("home")["home"]["five_hour_pct"], 41)
        self.limits("old", [(600, 60)], self.now - 10)  # reset already
        self.assertIsNone(self.store.latest_limits()["old"]["five_hour_pct"])


class AlertTest(Base):
    def setUp(self):
        super().setUp()
        self.notifier = FakeNotifier()
        self.engine = alerts.AlertEngine(self.store, self.config, self.notifier)

    def sample(self, pct, resets, window="five_hour"):
        return {f"{window}_pct": pct, f"{window}_resets": resets}

    def test_thresholds_fire_once_per_window(self):
        resets = self.now + 2 * 3600
        self.engine.on_limits("work", self.sample(50, resets), self.now)
        self.assertEqual(self.notifier.sent, [])
        self.engine.on_limits("work", self.sample(81, resets), self.now)
        self.engine.on_limits("work", self.sample(83, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("81%", self.notifier.sent[0][0])
        self.assertIn("work", self.notifier.sent[0][1])
        # next window: fires again
        self.engine.on_limits("work", self.sample(85, resets + 5 * 3600), self.now)
        self.assertEqual(len(self.notifier.sent), 2)
        # another account is separate
        self.engine.on_limits("home", self.sample(85, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 3)

    def test_a_jump_sends_one_alert(self):
        resets = self.now + 3600
        self.engine.on_limits("work", self.sample(97, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("97%", self.notifier.sent[0][0])
        self.engine.on_limits("work", self.sample(98, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 1)  # 80 was folded in, 95 already sent
        shown = self.engine.recent()
        self.assertEqual(len(shown), 1)

    def test_forecast_alert(self):
        resets = self.now + 2 * 3600
        self.limits("work", [(1800 - i * 300, 40 + i * 4) for i in range(7)], resets)  # 64% now, 48%/h
        self.engine.on_limits("work", self.sample(64, resets), self.now)
        self.assertEqual(self.notifier.sent, [])  # 45 minutes away, beyond the 30-minute default
        self.config.update({"alerts": {"forecast_minutes": 60}})
        self.engine.on_limits("work", self.sample(64, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("current pace", self.notifier.sent[0][1])
        self.engine.on_limits("work", self.sample(64, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_reset_notice_and_switches(self):
        resets = self.now + 600
        self.engine.on_limits("work", self.sample(90, resets), self.now)
        self.engine.check_resets(self.now)
        self.assertEqual(len(self.notifier.sent), 1)
        self.engine.check_resets(resets + 60)
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertIn("reset", self.notifier.sent[1][0])
        self.engine.check_resets(resets + 120)
        self.assertEqual(len(self.notifier.sent), 2)

        self.config.update({"alerts": {"desktop": False}})
        self.engine.on_limits("other", self.sample(90, resets), self.now)
        self.assertEqual(len(self.notifier.sent), 2)  # recorded, not shown
        self.assertEqual(self.engine.recent(visible="other")[0]["delivered"], None)
        self.config.update({"alerts": {"enabled": False}})
        self.engine.on_limits("third", self.sample(99, resets), self.now)
        self.assertEqual(self.engine.recent(visible="third"), [])


class SessionAndPromptTest(Base):
    def test_hints(self):
        h = insights.session_hints({"ctx_used_pct": 85, "requests": 3, "cache_read_tokens": 0,
                                    "input_tokens": 1, "cache_creation_tokens": 0})
        self.assertEqual([x["kind"] for x in h], ["context"])
        self.assertIn("/compact", h[0]["text"])
        heavy = insights.session_hints({"ctx_used_pct": 40, "requests": 30, "cache_read_tokens": 30 * 150_000,
                                        "input_tokens": 3000, "cache_creation_tokens": 10})
        self.assertEqual([x["kind"] for x in heavy], ["heavy"])
        self.assertAlmostEqual(insights.cache_ratio({"cache_read_tokens": 90, "input_tokens": 5,
                                                     "cache_creation_tokens": 5}), 90.0)
        self.assertIsNone(insights.cache_ratio({}))

    def test_top_prompts_and_export(self):
        t = self.now - 600
        self.store.add_requests([req("a", "s1", t, prompt="p1", cost=0.5),
                                 req("b", "s1", t + 5, prompt="p1", cost=0.25),
                                 req("c", "s1", t + 60, prompt="p2", cost=0.1),
                                 req("d", "s2", t + 70, prompt="p3", cost=0.9, account="home")])
        self.store.add_prompts([{"prompt_id": "p1", "session_id": "s1", "ts": t, "length": 321,
                                 "account": "work", "strong": True}])
        top = insights.top_prompts(self.store, self.now - 3600, self.now)
        self.assertEqual([p["prompt_id"] for p in top], ["p3", "p1", "p2"])
        self.assertEqual(top[1]["requests"], 2)
        self.assertAlmostEqual(top[1]["cost_usd"], 0.75)
        self.assertEqual(top[1]["prompt_length"], 321)
        self.assertEqual([p["prompt_id"] for p in insights.top_prompts(self.store, self.now - 3600,
                                                                       self.now, account="work")],
                         ["p1", "p2"])
        rows = list(insights.export_rows(self.store, self.now - 3600, self.now, "work"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[0]), len(insights.CSV_COLUMNS))
        self.assertEqual(list(insights.export_rows(self.store, self.now - 30, self.now)), [])


class HealthTest(Base):
    def statusline(self, sid, account, n=4, spacing=300):
        for k in range(n):
            self.store.add_statusline({"session_id": sid, "ts": self.now - (n - 1 - k) * spacing,
                                       "context_window": {"used_percentage": 10}}, account, True)

    def test_status_line_without_telemetry(self):
        self.statusline("s1", "laptop")
        issues = insights.health(self.store, [], now=self.now)
        self.assertEqual([i["key"] for i in issues], ["telemetry:laptop"])
        self.store.add_requests([req("r1", "s1", self.now - 10, account="laptop")])
        self.assertEqual(insights.health(self.store, [], now=self.now), [])

    def test_never_and_quiet_accounts(self):
        self.store.add_requests([req("r1", "s1", self.now - 5 * 86400, account="old")])
        old_key = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.now - 10 * 86400))
        new_key = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.now - 2 * 86400))
        keyed = [{"account": "old", "created": old_key}, {"account": "new", "created": new_key},
                 {"account": "fresh", "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.now - 60))}]
        keys = [i["key"] for i in insights.health(self.store, keyed, quiet_days=3, now=self.now)]
        self.assertEqual(sorted(keys), ["never:new", "quiet:old"])  # "fresh" gets a day's grace
        keys = [i["key"] for i in insights.health(self.store, keyed[:1], quiet_days=7, now=self.now)]
        self.assertEqual(keys, [])
        # a scoped viewer only sees its own account's issues
        self.assertEqual([i["key"] for i in insights.health(self.store, keyed, visible="old", now=self.now)],
                         ["quiet:old"])

    def test_update_failure(self):
        issues = insights.health(self.store, [], update_status={
            "last_result": {"ok": False, "tag": "v9.9.9", "at": self.now - 60, "error": "smoke test failed"}}, now=self.now)
        self.assertEqual(issues[0]["key"], "update-failed:v9.9.9")


if __name__ == "__main__":
    unittest.main()
