import unittest

from ai_resident_eval.observation import (
    BackoffQueue, HeartbeatMonitor, KillSwitch, daily_report, run_preflight,
)


class ObservationTests(unittest.TestCase):
    def test_heartbeat_degraded_critical_and_recovery(self):
        monitor = HeartbeatMonitor()
        monitor.ingest("tenant-a", 1000, version="1")
        self.assertEqual(monitor.check("tenant-a", 1100)["status"], "ok")
        self.assertEqual(monitor.check("tenant-a", 1180)["status"], "degraded")
        self.assertEqual(monitor.check("tenant-a", 1600)["status"], "critical")
        monitor.ingest("tenant-a", 1601)
        recovered = monitor.check("tenant-a", 1601)
        self.assertEqual(recovered["status"], "ok")
        self.assertTrue(recovered["recovered"])
        self.assertEqual(monitor.check("missing", 1601)["status"], "critical")

    def test_preflight_disables_only_affected_feature(self):
        report = run_preflight({
            "bot_token_valid": True, "send_messages": True, "target_channels": True,
            "vc_connect": True, "consent_role": False, "transcription_quota": True,
            "sql_writable": True, "core_reachable": True, "tenant_token_valid": True,
        })
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], ["consent_role"])
        self.assertEqual(report["disabled_features"], ["vc_listening"])
        self.assertIn("text_posting", report["enabled_features"])

    def test_backoff_dead_letter_and_no_head_blocking(self):
        queue = BackoffQueue(max_attempts=2, base_backoff_seconds=30)
        self.assertTrue(queue.enqueue("bad", now=0))
        self.assertTrue(queue.enqueue("good", now=0))
        self.assertFalse(queue.enqueue("good", now=0))  # idempotent enqueue

        def sender(item):
            if item.item_id == "bad":
                raise RuntimeError("synthetic failure")

        first = queue.process(0, sender)
        self.assertEqual(first["delivered"], ["good"])
        self.assertEqual(first["deferred"], ["bad"])
        self.assertEqual(queue.process(29, sender)["deferred"], [])
        second = queue.process(30, sender)
        self.assertEqual(second["dead_letter"], ["bad"])
        self.assertEqual([x.item_id for x in queue.dead_letters], ["bad"])
        self.assertTrue(queue.requeue_dead_letter("bad", now=100))
        self.assertEqual(queue.process(100, lambda item: None)["delivered"], ["bad"])

    def test_kill_switch_latches_and_requires_human_reset(self):
        switch = KillSwitch(window_seconds=60, max_posts_in_window=2, max_duplicate_posts=3)
        switch.record_post(0, "a")
        switch.record_post(10, "b")
        status = switch.record_post(20, "c")
        self.assertTrue(status["tripped"])
        self.assertEqual(status["reason"], "post_rate_exceeded")
        self.assertFalse(switch.reset(actor="operator", human_confirmed=False))
        self.assertTrue(switch.reset(actor="operator", human_confirmed=True))
        status = switch.record_post(30, "x", consent_violation_suspected=True)
        self.assertEqual(status["reason"], "consent_violation_suspected")

    def test_daily_report_aggregates_metadata_only(self):
        report = daily_report([
            {"date": "2026-12-16", "kind": "post", "cost_jpy": 1.25, "health": "ok"},
            {"date": "2026-12-16", "kind": "post", "cost_jpy": 2.75, "health": "degraded"},
            {"date": "2026-12-16", "kind": "silence"},
            {"date": "2026-12-16", "kind": "dead_letter"},
            {"date": "2026-12-15", "kind": "post", "cost_jpy": 99},
        ], date="2026-12-16")
        self.assertEqual(report["posts"], 2)
        self.assertEqual(report["silences"], 1)
        self.assertEqual(report["dead_letters"], 1)
        self.assertEqual(report["cost_jpy"], 4.0)
        self.assertEqual(report["health"], "degraded")
        self.assertIn("Daily observation report", report["markdown"])


if __name__ == "__main__":
    unittest.main()
