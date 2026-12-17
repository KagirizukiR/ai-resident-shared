"""Budget-capped evaluation runner.

The runner owns the execution discipline for a real-model evaluation run:
one scenario at a time, a hard yen budget that stops the run before the
next call, bounded retries, and a failure-rate stop.  It has no network
capability of its own; the generator callable is injected (mock in tests,
a real-model adapter outside eval/ when actually run).  API keys never
enter this module.

Scoring (``evaluate``) only runs on a complete set, because the monthly
cost projection assumes the full representative mix.  A stopped run
returns the partial generations and the stop reason instead of a report,
so a partial run can never be mistaken for a pass/fail judgment.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from .harness import (
    Criteria, EvaluationReport, Generation, Scenario, evaluate,
    generation_cost_jpy,
)


@dataclass(frozen=True)
class BudgetRunResult:
    completed: int
    total: int
    spent_jpy: float
    budget_jpy: float
    failures: int
    stopped_reason: str | None  # None / "budget" / "failure_rate"
    generations: tuple[Generation, ...]
    report: EvaluationReport | None  # only when every scenario completed


def run_evaluation_with_budget(
    scenarios: Sequence[Scenario],
    generator: Callable[[Scenario], Generation],
    *,
    budget_jpy: float,
    criteria: Criteria = Criteria(),
    max_retries: int = 2,
    max_failure_rate: float = 0.10,
    fx_jpy_per_usd: float = 155.0,
) -> BudgetRunResult:
    """Run scenarios under a hard budget; stop before exceeding it.

    The budget check uses the actual cost of completed generations and
    stops *before* starting a call that would begin with the budget
    already spent.  A single call may overshoot the budget by its own
    cost; callers who need a tighter bound should set the budget with
    one call's headroom.  Failed calls (after retries) count toward the
    failure rate and produce no generation; if the failure rate exceeds
    ``max_failure_rate`` the run stops as unhealthy rather than burning
    the remaining budget.
    """
    if budget_jpy <= 0:
        raise ValueError("budget_jpy must be positive")
    if not scenarios:
        raise ValueError("at least one scenario is required")
    generations: list[Generation] = []
    spent = 0.0
    failures = 0
    attempted = 0
    stopped_reason: str | None = None
    for scenario in scenarios:
        if spent >= budget_jpy:
            stopped_reason = "budget"
            break
        attempted += 1
        generation: Generation | None = None
        for _attempt in range(max_retries + 1):
            try:
                generation = generator(scenario)
                break
            except Exception:
                generation = None
        if generation is None:
            failures += 1
            if failures / attempted > max_failure_rate and attempted >= 10:
                stopped_reason = "failure_rate"
                break
            continue
        generations.append(generation)
        spent += generation_cost_jpy(generation, fx_jpy_per_usd=fx_jpy_per_usd)
    report = None
    if stopped_reason is None and len(generations) == len(scenarios):
        replay = iter(generations)
        report = evaluate(
            scenarios, lambda _s: next(replay),
            criteria=criteria, fx_jpy_per_usd=fx_jpy_per_usd)
    elif stopped_reason is None and failures:
        stopped_reason = "failure_rate"
    return BudgetRunResult(
        completed=len(generations), total=len(scenarios),
        spent_jpy=spent, budget_jpy=budget_jpy, failures=failures,
        stopped_reason=stopped_reason,
        generations=tuple(generations), report=report)
