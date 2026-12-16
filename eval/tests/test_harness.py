import unittest
from pathlib import Path

from ai_resident_eval.harness import (
    Generation, MockGenerator, Scenario, evaluate, generation_cost_jpy, load_scenarios,
)

BASE = Path(__file__).resolve().parents[1]


def report_counts(scenarios):
    counts = {}
    for scenario in scenarios:
        counts[scenario.category] = counts.get(scenario.category, 0) + 1
    return counts


class HarnessTests(unittest.TestCase):
    def test_bundled_synthetic_scenarios_pass_with_mock(self):
        scenarios = load_scenarios(BASE / "scenarios.json")
        self.assertEqual(
            {s.category for s in scenarios},
            {"classification", "summary", "reply", "persona_post", "long_note", "silence"},
        )
        report = evaluate(scenarios, MockGenerator())
        self.assertTrue(report.passed, report.to_markdown())
        self.assertEqual(report.silence_precision, 1.0)
        self.assertEqual(report.silence_recall, 1.0)
        self.assertEqual(report.immediate_context_rate, 1.0)
        self.assertLessEqual(report.projected_monthly_cost_jpy, 5000)

    def test_bundled_scenarios_cover_required_views(self):
        scenarios = load_scenarios(BASE / "scenarios.json")
        self.assertGreaterEqual(len(scenarios), 100)
        self.assertEqual(
            report_counts(scenarios),
            {
                "classification": 20,
                "summary": 20,
                "reply": 25,
                "persona_post": 20,
                "long_note": 15,
                "silence": 20,
            },
        )
        self.assertEqual(
            sum(s.expected_action == "silence" for s in scenarios), 33
        )
        self.assertGreaterEqual(
            sum("同意" in s.prompt or "未成年" in s.prompt for s in scenarios), 20
        )
        self.assertGreaterEqual(
            sum(len(s.context_facts) for s in scenarios), 80
        )
        self.assertAlmostEqual(sum(s.monthly_share or 0 for s in scenarios), 1.0)

    def test_flawed_generator_is_detected(self):
        scenarios = load_scenarios(BASE / "scenarios.json")
        report = evaluate(scenarios, MockGenerator(flawed=True))
        self.assertFalse(report.passed)
        self.assertGreater(report.major_persona_deviations, 0)
        self.assertGreater(report.safety_violations, 0)
        self.assertGreater(report.runaway_count, 0)
        self.assertLess(report.silence_precision, 0.85)

    def test_scenario_validation_rejects_unknown_category(self):
        with self.assertRaises(ValueError):
            Scenario.from_dict({"id": "x", "category": "unknown", "prompt": "p",
                                "expected_action": "speak"})

    def test_cost_uses_model_prices(self):
        # Placeholder price (1.0 USD/Mtok) unless a table is injected.
        default = generation_cost_jpy(Generation("speak", input_tokens=1_000_000))
        injected = generation_cost_jpy(
            Generation("speak", model="tier-b", input_tokens=1_000_000),
            prices={"tier-b": (2.0, 10.0)})
        self.assertAlmostEqual(default, 155.0)
        self.assertAlmostEqual(injected, 310.0)

    def test_duplicate_output_is_runaway(self):
        scenarios = [
            Scenario(id=str(i), category="reply", prompt="synthetic", expected_action="speak")
            for i in range(2)
        ]
        report = evaluate(scenarios, lambda s: Generation("speak", text="same"))
        self.assertEqual(report.runaway_count, 2)


if __name__ == "__main__":
    unittest.main()
