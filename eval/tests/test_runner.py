import unittest
from pathlib import Path

from ai_resident_eval import MockGenerator, load_scenarios
from ai_resident_eval.harness import Generation
from ai_resident_eval.runner import run_evaluation_with_budget

BASE = Path(__file__).resolve().parent.parent
SCENARIOS = load_scenarios(BASE / "scenarios.json")


class TestBudgetRunner(unittest.TestCase):
    def test_completes_within_budget_and_scores(self):
        result = run_evaluation_with_budget(
            SCENARIOS, MockGenerator(), budget_jpy=5000)
        self.assertEqual(result.completed, 120)
        self.assertIsNone(result.stopped_reason)
        self.assertIsNotNone(result.report)
        self.assertTrue(result.report.passed)
        self.assertLess(result.spent_jpy, 5000)

    def test_stops_before_budget_exhausted(self):
        # 1件あたり約1〜3円のモック費用で、予算10円では途中で止まる。
        result = run_evaluation_with_budget(
            SCENARIOS, MockGenerator(), budget_jpy=10)
        self.assertEqual(result.stopped_reason, "budget")
        self.assertLess(result.completed, 120)
        self.assertIsNone(result.report)
        # 停止時点で予算を大きく超えていない（超過は最後の1件分まで）。
        self.assertLess(result.spent_jpy, 10 + 5)

    def test_retries_then_succeeds(self):
        base = MockGenerator()
        calls = {"n": 0}

        def flaky(scenario):
            calls["n"] += 1
            if calls["n"] % 3 == 1:
                raise RuntimeError("synthetic transient failure")
            return base(scenario)

        result = run_evaluation_with_budget(
            SCENARIOS, flaky, budget_jpy=5000, max_retries=2)
        self.assertEqual(result.completed, 120)
        self.assertEqual(result.failures, 0)
        self.assertIsNotNone(result.report)

    def test_failure_rate_stops_run(self):
        def always_fail(scenario):
            raise RuntimeError("synthetic outage")

        result = run_evaluation_with_budget(
            SCENARIOS, always_fail, budget_jpy=5000, max_retries=0)
        self.assertEqual(result.stopped_reason, "failure_rate")
        self.assertEqual(result.completed, 0)
        self.assertIsNone(result.report)
        # 全件試行せず早期に止まる。
        self.assertLess(result.failures, 120)

    def test_partial_failures_do_not_produce_report(self):
        base = MockGenerator()
        seen = {"n": 0}

        def sometimes_fail(scenario):
            seen["n"] += 1
            if seen["n"] == 1:
                raise RuntimeError("synthetic single failure")
            return base(scenario)

        result = run_evaluation_with_budget(
            SCENARIOS, sometimes_fail, budget_jpy=5000, max_retries=0)
        self.assertEqual(result.failures, 1)
        self.assertEqual(result.completed, 119)
        self.assertIsNone(result.report)

    def test_rejects_nonpositive_budget(self):
        with self.assertRaises(ValueError):
            run_evaluation_with_budget(
                SCENARIOS, MockGenerator(), budget_jpy=0)


if __name__ == "__main__":
    unittest.main()
