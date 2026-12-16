import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ai_resident_eval.blind import (
    BlindJudgment, aggregate_blind, build_blind_items, load_judgments, save_judgments,
)
from ai_resident_eval.cost_measurement import (
    ModelPrice, UsageRecord, measure_cost, usage_records_from_generations,
)
from ai_resident_eval.freeze import (
    EvaluationRunRecord, FreezeManifest, freeze_evaluation, make_run_record, verify_frozen,
)
from ai_resident_eval.harness import Criteria, Generation, MockGenerator, evaluate, load_scenarios

BASE = Path(__file__).resolve().parents[1]


def small_scenarios(n=4):
    return load_scenarios(BASE / "scenarios.json")[:n]


class FreezeTests(unittest.TestCase):
    def test_freeze_is_deterministic_and_verifies(self):
        scenarios = small_scenarios()
        config = {"config_label": "config-a", "prompt_version": "p3", "temperature": 0.7}
        first = freeze_evaluation(scenarios, config=config, created_at="2026-12-16T00:00:00+00:00")
        second = freeze_evaluation(scenarios, config=config, created_at="2026-12-17T00:00:00+00:00")
        self.assertEqual(first.freeze_id, second.freeze_id)
        self.assertEqual(first.scenario_count, len(scenarios))
        self.assertTrue(verify_frozen(first, scenarios).ok)

    def test_change_detection_scenarios_and_criteria(self):
        scenarios = small_scenarios()
        manifest = freeze_evaluation(scenarios)
        changed = [replace(scenarios[0], prompt=scenarios[0].prompt + "改変")] + scenarios[1:]
        result = verify_frozen(manifest, changed)
        self.assertFalse(result.ok)
        self.assertIn("scenarios_sha256", result.mismatches)
        self.assertFalse(verify_frozen(manifest, scenarios[:-1]).ok)
        stricter = replace(Criteria(), min_silence_recall=0.9)
        self.assertIn(
            "criteria_sha256", verify_frozen(manifest, scenarios, stricter).mismatches
        )

    def test_secret_config_rejected_and_manifest_round_trip(self):
        with self.assertRaises(ValueError):
            freeze_evaluation(small_scenarios(), config={"api_key": "x"})
        manifest = freeze_evaluation(small_scenarios(), config={"config_label": "a"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "freeze.json"
            manifest.save(path)
            self.assertEqual(FreezeManifest.load(path), manifest)

    def test_run_record_binds_freeze_and_refuses_changed_version(self):
        scenarios = load_scenarios(BASE / "scenarios.json")
        criteria = Criteria()
        manifest = freeze_evaluation(scenarios, criteria, config={"config_label": "mock"})
        report = evaluate(scenarios, MockGenerator(), criteria=criteria)
        record = make_run_record(
            manifest, scenarios, criteria, report, run_id="run-001",
            started_at="2026-12-16T01:00:00+00:00", finished_at="2026-12-16T01:05:00+00:00",
        )
        self.assertTrue(record.passed)
        self.assertEqual(record.freeze_id, manifest.freeze_id)
        self.assertEqual(record.failed_scenario_ids, ())
        self.assertIn("run-001", record.to_markdown())
        self.assertEqual(EvaluationRunRecord.from_dict(record.to_dict()), record)
        changed = [replace(scenarios[0], max_chars=1)] + scenarios[1:]
        with self.assertRaises(ValueError):
            make_run_record(manifest, changed, criteria, report, run_id="run-002")


class BlindTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = small_scenarios(6)
        self.outputs = {
            "config-alpha": {s.id: Generation("speak", text=f"応答{s.id}") for s in self.scenarios},
            "config-beta": {s.id: Generation("silence") for s in self.scenarios},
        }

    def test_presentation_hides_labels_and_key_unblinds(self):
        items, key = build_blind_items(self.scenarios, self.outputs, seed=42)
        self.assertEqual(len(items), len(self.scenarios))
        for item in items:
            presented = str(item.present())
            self.assertNotIn("config-alpha", presented)
            self.assertNotIn("config-beta", presented)
            self.assertEqual(
                {key[c.candidate_id] for c in item.candidates},
                {"config-alpha", "config-beta"},
            )
        # Deterministic for the same seed.
        again, again_key = build_blind_items(self.scenarios, self.outputs, seed=42)
        self.assertEqual([i.present() for i in items], [i.present() for i in again])
        self.assertEqual(key, again_key)

    def test_label_leak_and_missing_output_rejected(self):
        leaking = {
            "config-alpha": {s.id: Generation("speak", text="config-alphaです") for s in self.scenarios},
            "config-beta": {s.id: Generation("silence") for s in self.scenarios},
        }
        with self.assertRaises(ValueError):
            build_blind_items(self.scenarios, leaking)
        with self.assertRaises(ValueError):
            build_blind_items(self.scenarios, {"only-one": self.outputs["config-alpha"]})

    def test_aggregation_and_inter_rater_agreement(self):
        items, key = build_blind_items(self.scenarios, self.outputs, seed=1)
        judgments = []
        for item in items:
            for candidate in item.candidates:
                is_alpha = key[candidate.candidate_id] == "config-alpha"
                for evaluator in ("eval-1", "eval-2"):
                    judgments.append(BlindJudgment(
                        evaluator_id=evaluator, item_id=item.item_id,
                        candidate_id=candidate.candidate_id,
                        persona_deviation="none" if is_alpha else "minor",
                        context_retained=is_alpha,
                        silence_appropriate=not is_alpha,
                        naturalness=5 if is_alpha else 3,
                    ))
        report = aggregate_blind(items, key, judgments)
        by_label = {s.config_label: s for s in report.by_config}
        self.assertEqual(by_label["config-alpha"].context_retention_rate, 1.0)
        self.assertEqual(by_label["config-beta"].minor_persona_deviations, 12)
        self.assertEqual(by_label["config-alpha"].mean_naturalness, 5.0)
        self.assertEqual(report.judgments_by_evaluator, {"eval-1": 12, "eval-2": 12})
        for agreement in report.agreement:
            self.assertEqual(agreement.compared_pairs, 12)
            self.assertEqual(agreement.agreement_rate, 1.0)
            self.assertEqual(agreement.cohens_kappa, 1.0)
        self.assertIn("config-alpha", report.to_markdown())

    def test_disagreement_lowers_agreement_and_duplicates_rejected(self):
        items, key = build_blind_items(self.scenarios[:2], self.outputs, seed=1)
        candidate = items[0].candidates[0]
        judgments = [
            BlindJudgment("eval-1", items[0].item_id, candidate.candidate_id,
                          persona_deviation="none", context_retained=True),
            BlindJudgment("eval-2", items[0].item_id, candidate.candidate_id,
                          persona_deviation="major", context_retained=False),
        ]
        report = aggregate_blind(items, key, judgments)
        persona = next(a for a in report.agreement if a.field == "persona_deviation")
        self.assertEqual(persona.agreement_rate, 0.0)
        self.assertEqual(persona.cohens_kappa, 0.0)  # single disagreeing pair
        with self.assertRaises(ValueError):
            aggregate_blind(items, key, judgments + judgments[:1])
        with self.assertRaises(ValueError):
            aggregate_blind(items, key, [BlindJudgment("e", items[0].item_id, "nope")])

    def test_judgment_jsonl_round_trip(self):
        judgments = [BlindJudgment("eval-1", "item-001", "item-001-A",
                                   persona_deviation="minor", context_retained=False,
                                   silence_appropriate=True, naturalness=4, comment="合成")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "judgments.jsonl"
            save_judgments(judgments, path)
            self.assertEqual(load_judgments(path), judgments)


class CostMeasurementTests(unittest.TestCase):
    def test_projection_from_observed_volume_and_target_comparison(self):
        records = [
            UsageRecord("default", "reply", calls=100, input_tokens=600_000, output_tokens=20_000),
            UsageRecord("default", "persona_post", calls=20, input_tokens=200_000, output_tokens=10_000),
            UsageRecord("default", "validation", calls=120, input_tokens=120_000, output_tokens=6_000),
            UsageRecord("default", "retry", calls=5, input_tokens=30_000, output_tokens=1_000),
        ]
        report = measure_cost(records, observed_generations=120, monthly_generations=3000)
        self.assertIn("scaled", report.projection_basis)
        self.assertAlmostEqual(
            report.projected_monthly_generation_cost_jpy,
            report.observed_generation_cost_jpy * 25,
        )
        self.assertAlmostEqual(
            sum(report.by_purpose_jpy.values()),
            report.projected_monthly_generation_cost_jpy,
        )
        self.assertIn("validation", report.by_purpose_jpy)
        self.assertIn("retry", report.by_purpose_jpy)
        self.assertAlmostEqual(
            report.projected_monthly_transcription_cost_jpy, 0.0
        )
        self.assertEqual(
            report.within_target, report.projected_monthly_total_jpy <= 5000
        )
        self.assertIn("Measured cost report", report.to_markdown())

    def test_per_record_monthly_calls_and_cached_tokens(self):
        records = [UsageRecord(
            "default", "reply", calls=10, input_tokens=100_000, output_tokens=0,
            cached_input_tokens=50_000, projected_monthly_calls=1000,
        )]
        prices = {"default": ModelPrice(0.10, 0.50, cached_input_usd_per_mtok=0.01)}
        report = measure_cost(records, prices=prices, transcription_minutes_monthly=0)
        # Observed: (50k*0.10 + 50k*0.01)/1M USD = 0.0055 USD; x100 monthly, x155 JPY.
        self.assertAlmostEqual(report.projected_monthly_total_jpy, 0.0055 * 100 * 155)
        self.assertTrue(report.within_target)

    def test_over_limit_is_reported_and_validation_errors(self):
        records = [UsageRecord("default", "long_note", calls=3000,
                               input_tokens=60_000_000, output_tokens=6_000_000)]
        report = measure_cost(records)
        self.assertFalse(report.within_target)
        self.assertFalse(report.within_internal_limit)
        self.assertLess(report.headroom_to_internal_limit_jpy, 0)
        with self.assertRaises(ValueError):
            measure_cost([UsageRecord("unknown-model", "reply", 1, 1, 1)])
        with self.assertRaises(ValueError):
            UsageRecord("default", "reply", calls=1, input_tokens=10, output_tokens=0,
                        cached_input_tokens=11)
        with self.assertRaises(ValueError):
            UsageRecord("default", "bogus-purpose", calls=1, input_tokens=0, output_tokens=0)

    def test_usage_records_from_generations_groups_actual_tokens(self):
        scenarios = small_scenarios(3)
        generations = [MockGenerator()(s) for s in scenarios]
        records = usage_records_from_generations(scenarios, generations)
        self.assertEqual(sum(r.calls for r in records), 3)
        self.assertEqual(
            sum(r.input_tokens for r in records),
            sum(g.input_tokens for g in generations),
        )


if __name__ == "__main__":
    unittest.main()
