"""Measured-cost accounting for real-model evaluation runs.

Records carry *actual* token counts reported by a provider (filled in by an
adapter outside this package; no API is called here).  Costs are broken down
by model and by purpose so retries and classification/validation calls cannot
hide outside the headline generation cost, then projected to a month and
compared with a configurable monthly target and internal limit.
Real prices and targets are configured on the private side and
injected; defaults here are neutral placeholders.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Mapping, Sequence

from .harness import (
    DEFAULT_MODEL_PRICES_USD_PER_MTOK,
    Generation,
    Scenario,
)

PURPOSES = {
    "classification", "summary", "reply", "persona_post", "long_note",
    "silence", "validation", "retry", "other",
}


@dataclass(frozen=True)
class ModelPrice:
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    cached_input_usd_per_mtok: float | None = None  # defaults to input price

    def __post_init__(self) -> None:
        if min(self.input_usd_per_mtok, self.output_usd_per_mtok) < 0:
            raise ValueError("model prices must not be negative")
        if self.cached_input_usd_per_mtok is not None and self.cached_input_usd_per_mtok < 0:
            raise ValueError("model prices must not be negative")


DEFAULT_PRICES: dict[str, ModelPrice] = {
    model: ModelPrice(input_price, output_price)
    for model, (input_price, output_price) in DEFAULT_MODEL_PRICES_USD_PER_MTOK.items()
}


@dataclass(frozen=True)
class UsageRecord:
    """Actual usage for a batch of calls of one model and purpose."""

    model: str
    purpose: str
    calls: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0  # subset of input_tokens served from cache
    projected_monthly_calls: float | None = None  # per-record monthly volume

    def __post_init__(self) -> None:
        if self.purpose not in PURPOSES:
            raise ValueError(f"unknown purpose: {self.purpose!r}")
        if min(self.calls, self.input_tokens, self.output_tokens,
               self.cached_input_tokens) < 0:
            raise ValueError("usage counts must not be negative")
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached_input_tokens cannot exceed input_tokens")
        if self.projected_monthly_calls is not None and self.projected_monthly_calls < 0:
            raise ValueError("projected_monthly_calls must not be negative")

    def cost_usd(self, price: ModelPrice) -> float:
        cached_price = (
            price.cached_input_usd_per_mtok
            if price.cached_input_usd_per_mtok is not None
            else price.input_usd_per_mtok
        )
        return (
            (self.input_tokens - self.cached_input_tokens) * price.input_usd_per_mtok
            + self.cached_input_tokens * cached_price
            + self.output_tokens * price.output_usd_per_mtok
        ) / 1_000_000


def usage_records_from_generations(
    scenarios: Sequence[Scenario],
    generations: Sequence[Generation],
) -> list[UsageRecord]:
    """Aggregate actual token counts from generations, grouped by model/purpose.

    Purpose is the scenario category.  Classification/validation/retry calls
    made outside the scenario generations must be added as their own records.
    """
    if len(scenarios) != len(generations):
        raise ValueError("scenarios and generations must have the same length")
    grouped: dict[tuple[str, str], list[int]] = {}
    for scenario, generation in zip(scenarios, generations):
        bucket = grouped.setdefault((generation.model, scenario.category), [0, 0, 0])
        bucket[0] += 1
        bucket[1] += generation.input_tokens
        bucket[2] += generation.output_tokens
    return [
        UsageRecord(model=model, purpose=purpose, calls=calls,
                    input_tokens=input_tokens, output_tokens=output_tokens)
        for (model, purpose), (calls, input_tokens, output_tokens) in sorted(grouped.items())
    ]


@dataclass(frozen=True)
class CostReport:
    observed_generation_cost_jpy: float
    projected_monthly_generation_cost_jpy: float
    projected_monthly_transcription_cost_jpy: float
    projected_monthly_total_jpy: float
    projection_basis: str
    total_calls: int
    total_input_tokens: int
    total_output_tokens: int
    by_model_jpy: Mapping[str, float]  # projected monthly
    by_purpose_jpy: Mapping[str, float]  # projected monthly
    target_monthly_cost_jpy: float
    internal_monthly_cost_limit_jpy: float
    within_target: bool
    within_internal_limit: bool
    headroom_to_target_jpy: float
    headroom_to_internal_limit_jpy: float
    fx_jpy_per_usd: float

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["by_model_jpy"] = dict(self.by_model_jpy)
        data["by_purpose_jpy"] = dict(self.by_purpose_jpy)
        return data

    def to_markdown(self) -> str:
        lines = [
            "# Measured cost report",
            "",
            f"- Projection basis: {self.projection_basis}",
            f"- Observed generation cost: ¥{self.observed_generation_cost_jpy:,.1f} "
            f"({self.total_calls} calls, input {self.total_input_tokens:,} tok, "
            f"output {self.total_output_tokens:,} tok)",
            f"- Projected monthly generation: ¥{self.projected_monthly_generation_cost_jpy:,.0f}",
            f"- Projected monthly transcription: ¥{self.projected_monthly_transcription_cost_jpy:,.0f}",
            f"- Projected monthly total: ¥{self.projected_monthly_total_jpy:,.0f}",
            f"- Target ¥{self.target_monthly_cost_jpy:,.0f}: "
            f"{'WITHIN' if self.within_target else 'OVER'} "
            f"(headroom ¥{self.headroom_to_target_jpy:,.0f})",
            f"- Internal limit ¥{self.internal_monthly_cost_limit_jpy:,.0f}: "
            f"{'WITHIN' if self.within_internal_limit else 'OVER'} "
            f"(headroom ¥{self.headroom_to_internal_limit_jpy:,.0f})",
            "",
            "## Projected monthly by model",
        ]
        lines.extend(f"- {m}: ¥{v:,.0f}" for m, v in sorted(self.by_model_jpy.items()))
        lines += ["", "## Projected monthly by purpose"]
        lines.extend(f"- {p}: ¥{v:,.0f}" for p, v in sorted(self.by_purpose_jpy.items()))
        return "\n".join(lines) + "\n"


def measure_cost(
    records: Sequence[UsageRecord],
    *,
    prices: Mapping[str, ModelPrice] | None = None,
    fx_jpy_per_usd: float = 155.0,
    monthly_generations: int = 3000,
    observed_generations: int | None = None,
    transcription_minutes_monthly: float = 1500,
    transcription_usd_per_minute: float = 0.0,
    target_monthly_cost_jpy: float = 5_000,
    internal_monthly_cost_limit_jpy: float = 10_000,
) -> CostReport:
    """Project measured usage to a month and compare with target/limit.

    Projection basis, in priority order:

    1. If every record carries ``projected_monthly_calls``, each record is
       scaled by ``projected_monthly_calls / calls``.
    2. Else if ``observed_generations`` is given (the generation volume the
       records were measured over), everything scales by
       ``monthly_generations / observed_generations``.
    3. Else the records are treated as one month of actual usage as-is.
    """
    if not records:
        raise ValueError("at least one usage record is required")
    price_table = dict(DEFAULT_PRICES if prices is None else prices)
    for record in records:
        if record.model not in price_table:
            raise ValueError(f"no price configured for model {record.model!r}")

    if all(r.projected_monthly_calls is not None for r in records):
        basis = "per-record projected_monthly_calls"
        factors = [
            (r.projected_monthly_calls or 0.0) / r.calls if r.calls else 0.0
            for r in records
        ]
    elif observed_generations is not None:
        if observed_generations <= 0:
            raise ValueError("observed_generations must be positive")
        basis = f"scaled {observed_generations} observed -> {monthly_generations} monthly generations"
        factors = [monthly_generations / observed_generations] * len(records)
    else:
        basis = "records treated as one month of actual usage"
        factors = [1.0] * len(records)

    observed_jpy = 0.0
    by_model: dict[str, float] = {}
    by_purpose: dict[str, float] = {}
    for record, factor in zip(records, factors):
        cost_jpy = record.cost_usd(price_table[record.model]) * fx_jpy_per_usd
        observed_jpy += cost_jpy
        by_model[record.model] = by_model.get(record.model, 0.0) + cost_jpy * factor
        by_purpose[record.purpose] = by_purpose.get(record.purpose, 0.0) + cost_jpy * factor

    monthly_generation = sum(by_model.values())
    monthly_transcription = (
        transcription_minutes_monthly * transcription_usd_per_minute * fx_jpy_per_usd
    )
    total = monthly_generation + monthly_transcription
    return CostReport(
        observed_generation_cost_jpy=observed_jpy,
        projected_monthly_generation_cost_jpy=monthly_generation,
        projected_monthly_transcription_cost_jpy=monthly_transcription,
        projected_monthly_total_jpy=total,
        projection_basis=basis,
        total_calls=sum(r.calls for r in records),
        total_input_tokens=sum(r.input_tokens for r in records),
        total_output_tokens=sum(r.output_tokens for r in records),
        by_model_jpy=by_model,
        by_purpose_jpy=by_purpose,
        target_monthly_cost_jpy=target_monthly_cost_jpy,
        internal_monthly_cost_limit_jpy=internal_monthly_cost_limit_jpy,
        within_target=total <= target_monthly_cost_jpy,
        within_internal_limit=total <= internal_monthly_cost_limit_jpy,
        headroom_to_target_jpy=target_monthly_cost_jpy - total,
        headroom_to_internal_limit_jpy=internal_monthly_cost_limit_jpy - total,
        fx_jpy_per_usd=fx_jpy_per_usd,
    )
