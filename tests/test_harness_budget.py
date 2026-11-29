"""Tests for harness/budget.py: step, token, cost, and wall-time limits.

Wall time uses an injected fake clock, never a real sleep.
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.budget import Budget, BudgetTracker  # noqa: E402
from harness.llm import Usage  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def _tracker(clock=None, **limits) -> BudgetTracker:
    base = dict(max_steps=None, max_tokens=None, max_cost_usd=None, max_wall_s=None)
    base.update(limits)
    return BudgetTracker(Budget(**base), clock=clock or FakeClock())


class TestLimits(unittest.TestCase):
    def test_step_limit(self):
        t = _tracker(max_steps=2)
        self.assertIsNone(t.exceeded())
        t.charge(Usage())
        self.assertIsNone(t.exceeded())
        t.charge(Usage())
        self.assertEqual(t.exceeded(), "steps")  # no room for a third step

    def test_token_limit(self):
        t = _tracker(max_tokens=100)
        t.charge(Usage(input_tokens=40, output_tokens=20))
        self.assertIsNone(t.exceeded())
        t.charge(Usage(input_tokens=30, output_tokens=9))
        self.assertIsNone(t.exceeded())  # 99 of 100
        t.charge(Usage(input_tokens=1))
        self.assertEqual(t.exceeded(), "tokens")

    def test_cost_limit(self):
        t = _tracker(max_cost_usd=0.5)
        t.charge(Usage(cost_usd=0.25))
        self.assertIsNone(t.exceeded())
        t.charge(Usage(cost_usd=0.25))
        self.assertEqual(t.exceeded(), "cost")
        # Float drift does not slip under the limit: 0.7 + 0.1 + 0.1 + 0.1 reaches 1.0.
        t2 = _tracker(max_cost_usd=1.0)
        for c in (0.7, 0.1, 0.1, 0.1):
            t2.charge(Usage(cost_usd=c))
        self.assertEqual(t2.exceeded(), "cost")

    def test_wall_time_limit(self):
        clock = FakeClock(start=1000.0)
        t = _tracker(clock=clock, max_wall_s=60)
        clock.now = 1059.9
        self.assertIsNone(t.exceeded())
        clock.now = 1060.0
        self.assertEqual(t.exceeded(), "wall_time")

    def test_first_limit_reported(self):
        clock = FakeClock()
        t = _tracker(clock=clock, max_steps=5, max_tokens=10, max_cost_usd=1.0, max_wall_s=30)
        t.charge(Usage(input_tokens=10))
        self.assertEqual(t.exceeded(), "tokens")
        # Later limits do not replace the first one hit.
        t.charge(Usage(cost_usd=2.0))
        clock.now += 100
        self.assertEqual(t.exceeded(), "tokens")
        # Several limits crossed by one charge: fixed order steps, tokens, cost, wall_time.
        t2 = _tracker(max_steps=1, max_tokens=1, max_cost_usd=0.01)
        t2.charge(Usage(input_tokens=5, cost_usd=1.0))
        self.assertEqual(t2.exceeded(), "steps")

    def test_no_limits_never_exceeded(self):
        clock = FakeClock()
        t = _tracker(clock=clock)
        for _ in range(50):
            t.charge(Usage(input_tokens=10**6, output_tokens=10**6, cost_usd=100.0))
        clock.now += 10**6
        self.assertIsNone(t.exceeded())

    def test_clock_going_backwards_is_not_negative_time(self):
        clock = FakeClock(start=500.0)
        t = _tracker(clock=clock, max_wall_s=10)
        clock.now = 400.0
        self.assertIsNone(t.exceeded())
        self.assertEqual(t.snapshot()["elapsed_s"], 0.0)


class TestValidation(unittest.TestCase):
    def test_budget_rejects_bad_limits(self):
        for kw in ({"max_steps": 0}, {"max_steps": -1}, {"max_steps": 1.5},
                   {"max_steps": True}, {"max_tokens": 0}, {"max_tokens": "10"},
                   {"max_cost_usd": -0.1}, {"max_cost_usd": math.nan},
                   {"max_cost_usd": math.inf}, {"max_cost_usd": False},
                   {"max_wall_s": 0}, {"max_wall_s": math.inf}, {"max_wall_s": "60"}):
            base = dict(max_steps=None, max_tokens=None, max_cost_usd=None, max_wall_s=None)
            base.update(kw)
            with self.assertRaises((TypeError, ValueError), msg=kw):
                Budget(**base)
        Budget(max_steps=1, max_tokens=1, max_cost_usd=0.01, max_wall_s=0.5)

    def test_charge_rejects_bad_usage(self):
        t = _tracker(max_steps=10)
        for bad in (None, {"input_tokens": 1}, Usage(input_tokens=-1),
                    Usage(output_tokens=1.5), Usage(input_tokens=True),
                    Usage(cost_usd=-0.01), Usage(cost_usd=math.nan), Usage(cost_usd=math.inf),
                    Usage(cost_usd="0.1")):
            with self.assertRaises((TypeError, ValueError), msg=bad):
                t.charge(bad)
        # A rejected charge changes nothing.
        self.assertEqual(t.snapshot()["steps"], 0)

    def test_tracker_requires_budget_and_callable_clock(self):
        with self.assertRaises(TypeError):
            BudgetTracker({"max_steps": 1})
        with self.assertRaises(TypeError):
            BudgetTracker(Budget(1, None, None, None), clock=5)


class TestSnapshot(unittest.TestCase):
    def test_snapshot(self):
        clock = FakeClock(start=10.0)
        t = _tracker(clock=clock, max_steps=3, max_tokens=1000)
        t.charge(Usage(input_tokens=100, output_tokens=50, cost_usd=0.02))
        t.charge(Usage(input_tokens=10, output_tokens=5, cost_usd=0.01))
        clock.now = 12.5
        snap = t.snapshot()
        self.assertEqual(snap["steps"], 2)
        self.assertEqual(snap["input_tokens"], 110)
        self.assertEqual(snap["output_tokens"], 55)
        self.assertEqual(snap["tokens"], 165)
        self.assertAlmostEqual(snap["cost_usd"], 0.03)
        self.assertEqual(snap["elapsed_s"], 2.5)
        self.assertIsNone(snap["exceeded"])
        self.assertEqual(snap["limits"], {"max_steps": 3, "max_tokens": 1000,
                                          "max_cost_usd": None, "max_wall_s": None})
        # The snapshot is a copy: changing it does not change the tracker.
        snap["steps"] = 99
        snap["limits"]["max_steps"] = 99
        self.assertEqual(t.snapshot()["steps"], 2)
        self.assertEqual(t.snapshot()["limits"]["max_steps"], 3)

    def test_snapshot_reads_clock_once(self):
        class SteppingClock:
            def __init__(self):
                self.now = 0.0

            def __call__(self):
                self.now += 1.0  # each read moves time forward
                return self.now

        t = BudgetTracker(Budget(None, None, None, 2.0), clock=SteppingClock())
        snap = t.snapshot()  # start=1.0; one read at 2.0
        self.assertEqual(snap["elapsed_s"], 1.0)
        self.assertIsNone(snap["exceeded"])
        snap = t.snapshot()  # one read at 3.0
        self.assertEqual(snap["elapsed_s"], 2.0)
        self.assertEqual(snap["exceeded"], "wall_time")

    def test_snapshot_reports_exceeded(self):
        t = _tracker(max_steps=1)
        t.charge(Usage())
        self.assertEqual(t.snapshot()["exceeded"], "steps")


if __name__ == "__main__":
    unittest.main()
