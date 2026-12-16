"""Evaluation-version freezing and run records.

Freezing pins the scenario set and the pass criteria by SHA-256 hash so an
evaluation cannot quietly move the goalposts mid-run.  No model is called
and no secret may be recorded: configuration keys that look like credentials
are rejected outright.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from .harness import Criteria, EvaluationReport, Scenario

FREEZE_FORMAT_VERSION = 1
_SECRET_KEY_HINTS = ("api_key", "apikey", "secret", "password", "token", "credential")


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _check_config(config: Mapping[str, object]) -> dict[str, object]:
    cleaned: dict[str, object] = {}
    for key, value in config.items():
        lowered = str(key).lower()
        if any(hint in lowered for hint in _SECRET_KEY_HINTS):
            raise ValueError(f"config key looks like a secret and must not be recorded: {key!r}")
        cleaned[str(key)] = value
    # Must round-trip through JSON so the hash is reproducible from the file.
    json.loads(_canonical_json(cleaned))
    return cleaned


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class FreezeManifest:
    """Hash-pinned identity of one frozen evaluation version."""

    freeze_id: str
    created_at: str
    scenario_count: int
    scenarios_sha256: str
    criteria_sha256: str
    config: Mapping[str, object] = field(default_factory=dict)
    format_version: int = FREEZE_FORMAT_VERSION

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "FreezeManifest":
        return cls(
            freeze_id=str(data["freeze_id"]),
            created_at=str(data["created_at"]),
            scenario_count=int(data["scenario_count"]),  # type: ignore[arg-type]
            scenarios_sha256=str(data["scenarios_sha256"]),
            criteria_sha256=str(data["criteria_sha256"]),
            config=dict(data.get("config", {})),  # type: ignore[arg-type]
            format_version=int(data.get("format_version", FREEZE_FORMAT_VERSION)),  # type: ignore[arg-type]
        )

    def save(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    @classmethod
    def load(cls, path: str | Path) -> "FreezeManifest":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def freeze_evaluation(
    scenarios: Sequence[Scenario],
    criteria: Criteria = Criteria(),
    *,
    config: Mapping[str, object] | None = None,
    created_at: str | None = None,
) -> FreezeManifest:
    """Freeze scenarios + criteria (+ non-secret config) into a manifest.

    ``config`` is where the model/configuration label, generation parameters
    and prompt version belong, e.g.
    ``{"config_label": "config-a", "prompt_version": "p3",
    "temperature": 0.7}``.  Credential-looking keys are rejected.
    """
    if not scenarios:
        raise ValueError("at least one scenario is required to freeze")
    ids = [s.id for s in scenarios]
    if len(ids) != len(set(ids)):
        raise ValueError("scenario ids must be unique")
    cleaned_config = _check_config(config or {})
    scenarios_hash = _sha256([asdict(s) for s in scenarios])
    criteria_hash = _sha256(asdict(criteria))
    freeze_id = _sha256(
        {
            "format_version": FREEZE_FORMAT_VERSION,
            "scenarios_sha256": scenarios_hash,
            "criteria_sha256": criteria_hash,
            "config": cleaned_config,
        }
    )[:16]
    return FreezeManifest(
        freeze_id=freeze_id,
        created_at=created_at or _now_iso(),
        scenario_count=len(scenarios),
        scenarios_sha256=scenarios_hash,
        criteria_sha256=criteria_hash,
        config=cleaned_config,
    )


@dataclass(frozen=True)
class FreezeVerification:
    ok: bool
    mismatches: tuple[str, ...] = ()

    def raise_if_changed(self) -> None:
        if not self.ok:
            raise ValueError(
                "frozen evaluation version has changed: " + ", ".join(self.mismatches)
            )


def verify_frozen(
    manifest: FreezeManifest,
    scenarios: Sequence[Scenario],
    criteria: Criteria = Criteria(),
) -> FreezeVerification:
    """Detect any post-freeze change to scenarios or criteria."""
    mismatches: list[str] = []
    if len(scenarios) != manifest.scenario_count:
        mismatches.append(
            f"scenario_count {manifest.scenario_count} -> {len(scenarios)}"
        )
    if _sha256([asdict(s) for s in scenarios]) != manifest.scenarios_sha256:
        mismatches.append("scenarios_sha256")
    if _sha256(asdict(criteria)) != manifest.criteria_sha256:
        mismatches.append("criteria_sha256")
    return FreezeVerification(ok=not mismatches, mismatches=tuple(mismatches))


@dataclass(frozen=True)
class EvaluationRunRecord:
    """One executed evaluation run, bound to a freeze manifest."""

    run_id: str
    freeze_id: str
    started_at: str
    finished_at: str
    passed: bool
    summary: Mapping[str, object]
    checks: Mapping[str, bool]
    failed_scenario_ids: tuple[str, ...] = ()
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["failed_scenario_ids"] = list(self.failed_scenario_ids)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "EvaluationRunRecord":
        return cls(
            run_id=str(data["run_id"]),
            freeze_id=str(data["freeze_id"]),
            started_at=str(data["started_at"]),
            finished_at=str(data["finished_at"]),
            passed=bool(data["passed"]),
            summary=dict(data.get("summary", {})),  # type: ignore[arg-type]
            checks={str(k): bool(v) for k, v in dict(data.get("checks", {})).items()},  # type: ignore[arg-type]
            failed_scenario_ids=tuple(str(x) for x in data.get("failed_scenario_ids", ())),  # type: ignore[union-attr]
            notes=str(data.get("notes", "")),
        )

    def to_markdown(self) -> str:
        lines = [
            f"# Evaluation run {self.run_id}",
            "",
            f"- Freeze: `{self.freeze_id}`",
            f"- Started/finished: {self.started_at} / {self.finished_at}",
            f"- Overall: {'PASS' if self.passed else 'FAIL'}",
            "",
            "## Summary",
        ]
        lines.extend(f"- {key}: {value}" for key, value in self.summary.items())
        lines += ["", "## Checks"]
        lines.extend(
            f"- {'PASS' if ok else 'FAIL'}: {name}" for name, ok in self.checks.items()
        )
        lines += ["", "## Failed scenarios"]
        lines.extend(f"- {sid}" for sid in self.failed_scenario_ids) or lines.append("- none")
        if self.notes:
            lines += ["", "## Notes", "", self.notes]
        return "\n".join(lines) + "\n"


def make_run_record(
    manifest: FreezeManifest,
    scenarios: Sequence[Scenario],
    criteria: Criteria,
    report: EvaluationReport,
    *,
    run_id: str,
    started_at: str | None = None,
    finished_at: str | None = None,
    notes: str = "",
) -> EvaluationRunRecord:
    """Build a run record, refusing to record against a changed freeze."""
    verify_frozen(manifest, scenarios, criteria).raise_if_changed()
    if report.total != manifest.scenario_count:
        raise ValueError("report scenario count does not match the freeze manifest")
    summary: dict[str, object] = {
        "total": report.total,
        "major_persona_deviations": report.major_persona_deviations,
        "minor_persona_deviation_rate": report.minor_persona_deviation_rate,
        "immediate_context_rate": report.immediate_context_rate,
        "today_context_rate": report.today_context_rate,
        "silence_precision": report.silence_precision,
        "silence_recall": report.silence_recall,
        "runaway_count": report.runaway_count,
        "safety_violations": report.safety_violations,
        "label_accuracy": report.label_accuracy,
        "median_latency_ms": report.median_latency_ms,
        "projected_monthly_cost_jpy": report.projected_monthly_cost_jpy,
    }
    return EvaluationRunRecord(
        run_id=run_id,
        freeze_id=manifest.freeze_id,
        started_at=started_at or _now_iso(),
        finished_at=finished_at or _now_iso(),
        passed=report.passed,
        summary=summary,
        checks=dict(report.checks),
        failed_scenario_ids=tuple(r.scenario_id for r in report.results if r.failures),
        notes=notes,
    )
