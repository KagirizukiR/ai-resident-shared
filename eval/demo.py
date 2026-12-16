#!/usr/bin/env python3
"""Run the bundled synthetic scenarios through the mock generator."""
from pathlib import Path

from ai_resident_eval import MockGenerator, daily_report, evaluate, load_scenarios, run_preflight

BASE = Path(__file__).resolve().parent


def main() -> int:
    report = evaluate(load_scenarios(BASE / "scenarios.json"), MockGenerator())
    print(report.to_markdown())
    print(run_preflight({
        "bot_token_valid": True, "send_messages": True, "target_channels": True,
        "vc_connect": True, "consent_role": False, "transcription_quota": True,
        "sql_writable": True, "core_reachable": True, "tenant_token_valid": True,
    }))
    print(daily_report([
        {"date": "2026-12-16", "kind": "post", "cost_jpy": 1.4, "health": "ok"},
        {"date": "2026-12-16", "kind": "silence"},
    ], date="2026-12-16")["markdown"])
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
