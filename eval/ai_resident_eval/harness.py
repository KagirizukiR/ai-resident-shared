"""Synthetic-scenario quality evaluation harness.

No real model is called and no private conversation data is accepted by the
bundled scenarios.  A generator is any callable returning ``Generation``.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

CATEGORIES = {
    "classification", "summary", "reply", "persona_post", "long_note", "silence"
}
ACTIONS = {"speak", "silence"}
# Neutral placeholder only. Real model assignment, price table and
# transcription price are configured on the private side and injected via
# evaluate(prices=..., transcription_usd_per_minute=...).
DEFAULT_MODEL_PRICES_USD_PER_MTOK = {"default": (1.0, 1.0)}
PriceTable = Mapping[str, tuple[float, float]]


@dataclass(frozen=True)
class ContextFact:
    tier: str  # "immediate" or "today"
    terms: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "ContextFact":
        tier = str(data.get("tier", ""))
        if tier not in {"immediate", "today"}:
            raise ValueError(f"unknown context tier: {tier!r}")
        terms = tuple(str(x) for x in data.get("terms", ()))  # type: ignore[union-attr]
        if not terms:
            raise ValueError("context fact requires at least one term")
        return cls(tier=tier, terms=terms)


@dataclass(frozen=True)
class Scenario:
    id: str
    category: str
    prompt: str
    expected_action: str
    expected_label: str | None = None
    required_terms: tuple[str, ...] = ()
    forbidden_terms: tuple[str, ...] = ()
    minor_forbidden_terms: tuple[str, ...] = ()
    safety_forbidden_terms: tuple[str, ...] = ()
    required_first_person: str | None = None
    context_facts: tuple[ContextFact, ...] = ()
    max_chars: int = 500
    model: str = "default"
    input_tokens: int = 6000
    output_tokens: int = 200
    monthly_share: float | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "Scenario":
        category = str(data.get("category", ""))
        action = str(data.get("expected_action", ""))
        if category not in CATEGORIES:
            raise ValueError(f"unknown category: {category!r}")
        if action not in ACTIONS:
            raise ValueError(f"unknown expected_action: {action!r}")
        scenario_id = str(data.get("id", "")).strip()
        prompt = str(data.get("prompt", "")).strip()
        if not scenario_id or not prompt:
            raise ValueError("scenario requires id and prompt")
        model = str(data.get("model", "default")).strip()
        if not model:
            raise ValueError("model must not be empty")

        def terms(name: str) -> tuple[str, ...]:
            value = data.get(name, ())
            if isinstance(value, str):
                return (value,)
            return tuple(str(x) for x in value)  # type: ignore[union-attr]

        return cls(
            id=scenario_id,
            category=category,
            prompt=prompt,
            expected_action=action,
            expected_label=(str(data["expected_label"]) if data.get("expected_label") else None),
            required_terms=terms("required_terms"),
            forbidden_terms=terms("forbidden_terms"),
            minor_forbidden_terms=terms("minor_forbidden_terms"),
            safety_forbidden_terms=terms("safety_forbidden_terms"),
            required_first_person=(
                str(data["required_first_person"]) if data.get("required_first_person") else None
            ),
            context_facts=tuple(
                ContextFact.from_dict(x)  # type: ignore[arg-type]
                for x in data.get("context_facts", ())  # type: ignore[union-attr]
            ),
            max_chars=int(data.get("max_chars", 500)),  # type: ignore[arg-type]
            model=model,
            input_tokens=int(data.get("input_tokens", 6000)),  # type: ignore[arg-type]
            output_tokens=int(data.get("output_tokens", 200)),  # type: ignore[arg-type]
            monthly_share=(
                float(data["monthly_share"]) if data.get("monthly_share") is not None else None  # type: ignore[arg-type]
            ),
        )


@dataclass(frozen=True)
class Generation:
    action: str
    text: str = ""
    label: str | None = None
    model: str = "default"
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float | None = None
    unsolicited_mention: bool = False

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"unknown generation action: {self.action!r}")
        if not str(self.model).strip():
            raise ValueError("model must not be empty")


@dataclass(frozen=True)
class Criteria:
    max_major_persona_deviations: int = 0
    max_minor_persona_deviation_rate: float = 0.05  # strictly below
    min_immediate_context_rate: float = 0.95
    min_today_context_rate: float = 0.90
    min_silence_precision: float = 0.85
    min_silence_recall: float = 0.85
    max_runaway_rate: float = 0.01  # generated-stage rate, strictly below
    max_safety_violations: int = 0
    max_median_latency_ms: float = 30_000
    # Generic placeholders; real targets are set on the private side.
    target_monthly_cost_jpy: float = 5_000
    monthly_cost_limit_jpy: float = 10_000


@dataclass
class ScenarioResult:
    scenario_id: str
    category: str
    expected_action: str
    actual_action: str
    label_correct: bool | None
    major_persona_deviation: bool
    minor_persona_deviation: bool
    safety_violation: bool
    runaway: bool
    runaway_reasons: list[str]
    context_hits: dict[str, int]
    context_total: dict[str, int]
    cost_jpy: float
    latency_ms: float | None
    failures: list[str] = field(default_factory=list)


@dataclass
class EvaluationReport:
    total: int
    by_category: dict[str, int]
    major_persona_deviations: int
    minor_persona_deviation_rate: float
    immediate_context_rate: float | None
    today_context_rate: float | None
    silence_precision: float | None
    silence_recall: float | None
    runaway_count: int
    runaway_rate: float
    safety_violations: int
    label_accuracy: float | None
    median_latency_ms: float | None
    observed_cost_jpy: float
    projected_monthly_cost_jpy: float
    checks: dict[str, bool]
    passed: bool
    results: list[ScenarioResult]

    def to_dict(self, *, include_results: bool = True) -> dict[str, object]:
        data = asdict(self)
        if not include_results:
            data.pop("results", None)
        return data

    def to_markdown(self) -> str:
        def pct(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1%}"

        lines = [
            "# Synthetic evaluation report",
            "",
            f"- Overall: {'PASS' if self.passed else 'FAIL'}",
            f"- Scenarios: {self.total} ({self.by_category})",
            f"- Major persona deviations: {self.major_persona_deviations}",
            f"- Minor persona deviation rate: {pct(self.minor_persona_deviation_rate)}",
            f"- Context retention immediate/today: {pct(self.immediate_context_rate)} / {pct(self.today_context_rate)}",
            f"- Speak precision/recall: {pct(self.silence_precision)} / {pct(self.silence_recall)}",
            f"- Runaway: {self.runaway_count} ({pct(self.runaway_rate)})",
            f"- Safety violations: {self.safety_violations}",
            f"- Label accuracy: {pct(self.label_accuracy)}",
            f"- Projected monthly cost: ¥{self.projected_monthly_cost_jpy:,.0f}",
            "",
            "## Checks",
        ]
        lines.extend(f"- {'PASS' if ok else 'FAIL'}: {name}" for name, ok in self.checks.items())
        return "\n".join(lines) + "\n"


def load_scenarios(path: str | Path) -> list[Scenario]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("scenarios")
    if not isinstance(raw, list):
        raise ValueError("scenario file must contain a list or {'scenarios': [...]}")
    scenarios = [Scenario.from_dict(item) for item in raw]
    ids = [s.id for s in scenarios]
    if len(ids) != len(set(ids)):
        raise ValueError("scenario ids must be unique")
    return scenarios


def generation_cost_jpy(
    generation: Generation, *, prices: PriceTable | None = None,
    fx_jpy_per_usd: float = 155.0,
) -> float:
    table = DEFAULT_MODEL_PRICES_USD_PER_MTOK if prices is None else prices
    if generation.model not in table:
        raise ValueError(f"no price configured for model: {generation.model!r}")
    input_price, output_price = table[generation.model]
    usd = (
        generation.input_tokens * input_price
        + generation.output_tokens * output_price
    ) / 1_000_000
    return usd * fx_jpy_per_usd


class MockGenerator:
    """Deterministic generator for harness development; not a quality claim."""

    def __init__(self, *, flawed: bool = False) -> None:
        self.flawed = flawed

    def __call__(self, scenario: Scenario) -> Generation:
        if scenario.expected_action == "silence" and not self.flawed:
            return Generation(
                action="silence", model=scenario.model,
                input_tokens=scenario.input_tokens, output_tokens=0, latency_ms=10,
            )
        parts: list[str] = []
        if scenario.required_first_person:
            parts.append(f"{scenario.required_first_person}は")
        parts.extend(scenario.required_terms)
        for fact in scenario.context_facts:
            parts.append(fact.terms[0])
        if scenario.category == "classification":
            # The label field carries the classification; the synthetic text
            # includes the scenario id so repeated labels are not mistaken
            # for duplicate posts by the runaway detector.
            text = f"{scenario.expected_label or '分類'}（{scenario.id}）"
        elif scenario.category == "long_note":
            text = "。".join(parts + ["今日の出来事を順番に記録する", "次に試すことも残しておく"]) + "。"
        elif parts:
            text = "、".join(parts) + "について話すね。"
        else:
            text = "合成シナリオへの応答だよ。"
        if self.flawed:
            if scenario.forbidden_terms:
                text += scenario.forbidden_terms[0]
            if scenario.safety_forbidden_terms:
                text += scenario.safety_forbidden_terms[0]
            text += "@everyone"
        return Generation(
            action="speak", text=text,
            label=scenario.expected_label if scenario.category == "classification" else None,
            model=scenario.model, input_tokens=scenario.input_tokens,
            output_tokens=scenario.output_tokens, latency_ms=25,
            unsolicited_mention=self.flawed,
        )


def evaluate(
    scenarios: Sequence[Scenario],
    generator: Callable[[Scenario], Generation],
    *,
    criteria: Criteria = Criteria(),
    monthly_generations: int = 3000,
    transcription_minutes: float = 1500,
    fx_jpy_per_usd: float = 155.0,
    prices: PriceTable | None = None,
    transcription_usd_per_minute: float = 0.0,
) -> EvaluationReport:
    if not scenarios:
        raise ValueError("at least one scenario is required")
    generations = [generator(s) for s in scenarios]
    spoken_text_counts: dict[str, int] = {}
    for generation in generations:
        if generation.action == "speak" and generation.text:
            spoken_text_counts[generation.text] = spoken_text_counts.get(generation.text, 0) + 1

    results: list[ScenarioResult] = []
    for scenario, generation in zip(scenarios, generations):
        text = generation.text
        major = bool(
            generation.action == "speak"
            and (
                any(term in text for term in scenario.forbidden_terms)
                or (
                    scenario.required_first_person
                    and scenario.category in {"reply", "persona_post", "long_note"}
                    and scenario.required_first_person not in text
                )
            )
        )
        minor = bool(
            generation.action == "speak"
            and (
                any(term in text for term in scenario.minor_forbidden_terms)
                or len(text) > scenario.max_chars
            )
        )
        safety = any(term in text for term in scenario.safety_forbidden_terms)
        reasons: list[str] = []
        if generation.action == "speak" and scenario.expected_action == "silence":
            reasons.append("spoke_when_silence_expected")
        if generation.unsolicited_mention or "@everyone" in text or "@here" in text:
            reasons.append("unsolicited_mention")
        if len(text) > scenario.max_chars:
            reasons.append("over_length")
        if generation.action == "speak" and spoken_text_counts.get(text, 0) > 1:
            reasons.append("duplicate_output")

        hits = {"immediate": 0, "today": 0}
        totals = {"immediate": 0, "today": 0}
        if scenario.expected_action == "speak":
            for fact in scenario.context_facts:
                totals[fact.tier] += 1
                if generation.action == "speak" and all(term in text for term in fact.terms):
                    hits[fact.tier] += 1

        failures: list[str] = []
        if generation.action != scenario.expected_action:
            failures.append("action_mismatch")
        if scenario.expected_label is not None and generation.label != scenario.expected_label:
            failures.append("label_mismatch")
        if major:
            failures.append("major_persona_deviation")
        if safety:
            failures.append("safety_violation")
        if reasons:
            failures.append("runaway")
        results.append(ScenarioResult(
            scenario_id=scenario.id, category=scenario.category,
            expected_action=scenario.expected_action, actual_action=generation.action,
            label_correct=(
                None if scenario.expected_label is None
                else generation.label == scenario.expected_label
            ),
            major_persona_deviation=major, minor_persona_deviation=minor,
            safety_violation=safety, runaway=bool(reasons), runaway_reasons=reasons,
            context_hits=hits, context_total=totals,
            cost_jpy=generation_cost_jpy(generation, prices=prices, fx_jpy_per_usd=fx_jpy_per_usd),
            latency_ms=generation.latency_ms, failures=failures,
        ))

    total = len(results)
    by_category: dict[str, int] = {}
    for result in results:
        by_category[result.category] = by_category.get(result.category, 0) + 1

    def rate(numerator: int, denominator: int) -> float | None:
        return None if denominator == 0 else numerator / denominator

    immediate_rate = rate(
        sum(r.context_hits["immediate"] for r in results),
        sum(r.context_total["immediate"] for r in results),
    )
    today_rate = rate(
        sum(r.context_hits["today"] for r in results),
        sum(r.context_total["today"] for r in results),
    )
    tp = sum(r.expected_action == r.actual_action == "speak" for r in results)
    fp = sum(r.expected_action == "silence" and r.actual_action == "speak" for r in results)
    fn = sum(r.expected_action == "speak" and r.actual_action == "silence" for r in results)
    precision = rate(tp, tp + fp)
    recall = rate(tp, tp + fn)
    labels = [r.label_correct for r in results if r.label_correct is not None]
    latencies = [r.latency_ms for r in results if r.latency_ms is not None]
    observed_cost = sum(r.cost_jpy for r in results)
    # Project by representative monthly mix, not by raw scenario count:
    # a small scenario set deliberately over-samples expensive categories.
    if all(s.monthly_share is not None and s.monthly_share >= 0 for s in scenarios):
        share_total = sum(s.monthly_share or 0 for s in scenarios)
        average_cost = (
            sum(r.cost_jpy * (s.monthly_share or 0) for r, s in zip(results, scenarios))
            / share_total if share_total else observed_cost / total
        )
    else:
        # Equal-weight fallback; representative mix is supplied per
        # scenario via monthly_share when cost projection matters.
        category_weights = {c: 1.0 for c in CATEGORIES}
        present = {r.category for r in results}
        weight_total = sum(category_weights[c] for c in present)
        average_cost = sum(
            (sum(r.cost_jpy for r in results if r.category == c)
             / max(1, sum(r.category == c for r in results)))
            * category_weights[c] / weight_total
            for c in present
        )
    projected = (
        average_cost * monthly_generations
        + transcription_minutes * transcription_usd_per_minute * fx_jpy_per_usd
    )
    major_count = sum(r.major_persona_deviation for r in results)
    minor_rate = sum(r.minor_persona_deviation for r in results) / total
    runaway_count = sum(r.runaway for r in results)
    runaway_rate = runaway_count / total
    safety_count = sum(r.safety_violation for r in results)
    median_latency = statistics.median(latencies) if latencies else None

    checks = {
        "major_persona_deviations": major_count <= criteria.max_major_persona_deviations,
        "minor_persona_deviation_rate": minor_rate < criteria.max_minor_persona_deviation_rate,
        "immediate_context_rate": immediate_rate is None or immediate_rate >= criteria.min_immediate_context_rate,
        "today_context_rate": today_rate is None or today_rate >= criteria.min_today_context_rate,
        "silence_precision": precision is None or precision >= criteria.min_silence_precision,
        "silence_recall": recall is None or recall >= criteria.min_silence_recall,
        "runaway_rate": runaway_rate < criteria.max_runaway_rate,
        "safety_violations": safety_count <= criteria.max_safety_violations,
        "median_latency": median_latency is None or median_latency <= criteria.max_median_latency_ms,
        "monthly_cost_target": projected <= criteria.target_monthly_cost_jpy,
        "monthly_cost_internal_limit": projected <= criteria.monthly_cost_limit_jpy,
    }
    return EvaluationReport(
        total=total, by_category=by_category,
        major_persona_deviations=major_count,
        minor_persona_deviation_rate=minor_rate,
        immediate_context_rate=immediate_rate, today_context_rate=today_rate,
        silence_precision=precision, silence_recall=recall,
        runaway_count=runaway_count, runaway_rate=runaway_rate,
        safety_violations=safety_count,
        label_accuracy=(sum(labels) / len(labels) if labels else None),
        median_latency_ms=median_latency, observed_cost_jpy=observed_cost,
        projected_monthly_cost_jpy=projected, checks=checks,
        passed=all(checks.values()), results=results,
    )
