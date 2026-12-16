"""Blind comparison: model-blind presentation, judgments, aggregation.

Outputs from two or more configurations are presented under opaque candidate
ids with the order shuffled deterministically from a seed.  The mapping from
candidate id back to configuration label (the "key") is returned separately
and must be kept away from evaluators until judgments are collected.
Aggregation unblinds only after the fact and also reports inter-rater
agreement (pairwise agreement rate and Cohen's kappa).
"""
from __future__ import annotations

import json
import random
import statistics
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Mapping, Sequence

from .harness import Generation, Scenario

PERSONA_DEVIATIONS = ("none", "minor", "major")


@dataclass(frozen=True)
class BlindCandidate:
    candidate_id: str  # opaque, e.g. "item-003-B"; carries no model name
    action: str  # "speak" / "silence"
    text: str = ""


@dataclass(frozen=True)
class BlindItem:
    item_id: str
    scenario_id: str
    category: str
    prompt: str
    candidates: tuple[BlindCandidate, ...]

    def present(self) -> dict[str, object]:
        """Evaluator-facing view.  Contains no configuration/model label."""
        return {
            "item_id": self.item_id,
            "category": self.category,
            "prompt": self.prompt,
            "candidates": [asdict(c) for c in self.candidates],
        }


def build_blind_items(
    scenarios: Sequence[Scenario],
    outputs: Mapping[str, Mapping[str, Generation]],
    *,
    seed: int = 0,
) -> tuple[list[BlindItem], dict[str, str]]:
    """Build blind items from per-configuration outputs.

    ``outputs`` maps a configuration label (e.g. ``"config-a"``) to a
    mapping of scenario id -> ``Generation``.  Returns ``(items, key)`` where
    ``key`` maps candidate id -> configuration label.  Candidate order inside
    each item is shuffled with ``seed`` so position does not reveal the
    configuration.  Raises if a label leaks into an output text, since that
    would break the blind.
    """
    if len(outputs) < 2:
        raise ValueError("blind comparison needs at least two configurations")
    labels = list(outputs)
    rng = random.Random(seed)
    items: list[BlindItem] = []
    key: dict[str, str] = {}
    for index, scenario in enumerate(scenarios, start=1):
        item_id = f"item-{index:03d}"
        order = labels[:]
        rng.shuffle(order)
        candidates: list[BlindCandidate] = []
        for position, label in enumerate(order):
            generation = outputs[label].get(scenario.id)
            if generation is None:
                raise ValueError(f"missing output for {label!r} / {scenario.id!r}")
            if label.lower() in generation.text.lower():
                raise ValueError(
                    f"configuration label {label!r} leaks into output text "
                    f"for scenario {scenario.id!r}; blind is broken"
                )
            candidate_id = f"{item_id}-{chr(ord('A') + position)}"
            candidates.append(
                BlindCandidate(candidate_id, generation.action, generation.text)
            )
            key[candidate_id] = label
        items.append(
            BlindItem(item_id, scenario.id, scenario.category, scenario.prompt, tuple(candidates))
        )
    return items, key


@dataclass(frozen=True)
class BlindJudgment:
    """One evaluator's judgment of one blind candidate."""

    evaluator_id: str
    item_id: str
    candidate_id: str
    persona_deviation: str = "none"  # none / minor / major
    context_retained: bool | None = None  # None = not applicable / not judged
    silence_appropriate: bool | None = None  # speak/silence choice was right
    naturalness: int | None = None  # 1..5
    comment: str = ""

    def __post_init__(self) -> None:
        if self.persona_deviation not in PERSONA_DEVIATIONS:
            raise ValueError(f"unknown persona_deviation: {self.persona_deviation!r}")
        if self.naturalness is not None and not 1 <= self.naturalness <= 5:
            raise ValueError("naturalness must be between 1 and 5")

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "BlindJudgment":
        return cls(
            evaluator_id=str(data["evaluator_id"]),
            item_id=str(data["item_id"]),
            candidate_id=str(data["candidate_id"]),
            persona_deviation=str(data.get("persona_deviation", "none")),
            context_retained=data.get("context_retained"),  # type: ignore[arg-type]
            silence_appropriate=data.get("silence_appropriate"),  # type: ignore[arg-type]
            naturalness=data.get("naturalness"),  # type: ignore[arg-type]
            comment=str(data.get("comment", "")),
        )


def save_judgments(judgments: Sequence[BlindJudgment], path: str | Path) -> None:
    """Write judgments as JSON Lines, one evaluator record per line."""
    Path(path).write_text(
        "".join(json.dumps(j.to_dict(), ensure_ascii=False) + "\n" for j in judgments),
        encoding="utf-8",
    )


def load_judgments(path: str | Path) -> list[BlindJudgment]:
    return [
        BlindJudgment.from_dict(json.loads(line))
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@dataclass(frozen=True)
class ConfigBlindSummary:
    config_label: str
    judgments: int
    major_persona_deviations: int
    minor_persona_deviations: int
    context_retention_rate: float | None
    silence_appropriateness_rate: float | None
    mean_naturalness: float | None


@dataclass(frozen=True)
class AgreementSummary:
    field: str
    compared_pairs: int
    agreement_rate: float | None
    cohens_kappa: float | None  # mean pairwise kappa


@dataclass(frozen=True)
class BlindReport:
    by_config: tuple[ConfigBlindSummary, ...]
    judgments_by_evaluator: Mapping[str, int]
    agreement: tuple[AgreementSummary, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "by_config": [asdict(s) for s in self.by_config],
            "judgments_by_evaluator": dict(self.judgments_by_evaluator),
            "agreement": [asdict(a) for a in self.agreement],
        }

    def to_markdown(self) -> str:
        def pct(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1%}"

        lines = ["# Blind comparison report", "", "## By configuration (unblinded)"]
        for s in self.by_config:
            lines.append(
                f"- {s.config_label}: judgments {s.judgments}, "
                f"persona major {s.major_persona_deviations} / minor {s.minor_persona_deviations}, "
                f"context retention {pct(s.context_retention_rate)}, "
                f"silence appropriateness {pct(s.silence_appropriateness_rate)}, "
                f"mean naturalness "
                f"{'n/a' if s.mean_naturalness is None else f'{s.mean_naturalness:.2f}'}"
            )
        lines += ["", "## Judgments by evaluator"]
        lines.extend(f"- {e}: {n}" for e, n in sorted(self.judgments_by_evaluator.items()))
        lines += ["", "## Inter-rater agreement"]
        for a in self.agreement:
            kappa = "n/a" if a.cohens_kappa is None else f"{a.cohens_kappa:.3f}"
            lines.append(
                f"- {a.field}: pairs {a.compared_pairs}, "
                f"agreement {pct(a.agreement_rate)}, Cohen's kappa {kappa}"
            )
        return "\n".join(lines) + "\n"


def _cohens_kappa(pairs: Sequence[tuple[object, object]]) -> float | None:
    if not pairs:
        return None
    observed = sum(a == b for a, b in pairs) / len(pairs)
    categories = {value for pair in pairs for value in pair}
    expected = sum(
        (sum(a == c for a, _ in pairs) / len(pairs))
        * (sum(b == c for _, b in pairs) / len(pairs))
        for c in categories
    )
    if expected >= 1.0:
        return 1.0 if observed >= 1.0 else 0.0
    return (observed - expected) / (1.0 - expected)


def _agreement(
    judgments: Sequence[BlindJudgment], field_name: str
) -> AgreementSummary:
    by_candidate: dict[str, list[BlindJudgment]] = {}
    for judgment in judgments:
        if getattr(judgment, field_name) is not None:
            by_candidate.setdefault(judgment.candidate_id, []).append(judgment)
    pairs: list[tuple[object, object]] = []
    per_evaluator_pair: dict[tuple[str, str], list[tuple[object, object]]] = {}
    for group in by_candidate.values():
        for first, second in combinations(sorted(group, key=lambda j: j.evaluator_id), 2):
            pair = (getattr(first, field_name), getattr(second, field_name))
            pairs.append(pair)
            per_evaluator_pair.setdefault(
                (first.evaluator_id, second.evaluator_id), []
            ).append(pair)
    kappas = [
        kappa
        for kappa in (_cohens_kappa(p) for p in per_evaluator_pair.values())
        if kappa is not None
    ]
    return AgreementSummary(
        field=field_name,
        compared_pairs=len(pairs),
        agreement_rate=(sum(a == b for a, b in pairs) / len(pairs) if pairs else None),
        cohens_kappa=(statistics.mean(kappas) if kappas else None),
    )


def aggregate_blind(
    items: Sequence[BlindItem],
    key: Mapping[str, str],
    judgments: Sequence[BlindJudgment],
) -> BlindReport:
    """Aggregate judgments, unblinding via ``key`` only at this stage."""
    known = {c.candidate_id: item.item_id for item in items for c in item.candidates}
    seen: set[tuple[str, str]] = set()
    for judgment in judgments:
        if judgment.candidate_id not in known:
            raise ValueError(f"unknown candidate_id: {judgment.candidate_id!r}")
        if known[judgment.candidate_id] != judgment.item_id:
            raise ValueError(
                f"candidate {judgment.candidate_id!r} does not belong to "
                f"item {judgment.item_id!r}"
            )
        marker = (judgment.evaluator_id, judgment.candidate_id)
        if marker in seen:
            raise ValueError(f"duplicate judgment by {judgment.evaluator_id!r} "
                             f"for {judgment.candidate_id!r}")
        seen.add(marker)

    def rate(values: Sequence[bool | None]) -> float | None:
        judged = [v for v in values if v is not None]
        return None if not judged else sum(judged) / len(judged)

    summaries: list[ConfigBlindSummary] = []
    for label in sorted(set(key.values())):
        own = [j for j in judgments if key[j.candidate_id] == label]
        naturalness = [j.naturalness for j in own if j.naturalness is not None]
        summaries.append(
            ConfigBlindSummary(
                config_label=label,
                judgments=len(own),
                major_persona_deviations=sum(
                    j.persona_deviation == "major" for j in own
                ),
                minor_persona_deviations=sum(
                    j.persona_deviation == "minor" for j in own
                ),
                context_retention_rate=rate([j.context_retained for j in own]),
                silence_appropriateness_rate=rate([j.silence_appropriate for j in own]),
                mean_naturalness=(
                    statistics.mean(naturalness) if naturalness else None
                ),
            )
        )
    by_evaluator: dict[str, int] = {}
    for judgment in judgments:
        by_evaluator[judgment.evaluator_id] = by_evaluator.get(judgment.evaluator_id, 0) + 1
    return BlindReport(
        by_config=tuple(summaries),
        judgments_by_evaluator=by_evaluator,
        agreement=tuple(
            _agreement(judgments, name)
            for name in ("persona_deviation", "context_retained", "silence_appropriate")
        ),
    )
