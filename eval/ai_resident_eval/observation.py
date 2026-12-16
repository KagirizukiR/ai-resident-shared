"""Automatic-observation prototype.

All state is in memory and all inputs are metadata.  This module deliberately
has no Discord, network, notification, or persistence implementation.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping


def _epoch(value: datetime | float | int) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


@dataclass
class HeartbeatState:
    tenant_id: str
    last_seen_at: float | None = None
    version: str | None = None
    metrics: dict[str, object] = field(default_factory=dict)
    status: str = "unknown"


class HeartbeatMonitor:
    """Detect missing Edge heartbeats.

    Defaults follow product-readiness: 60-second interval, degraded after
    three missed intervals, critical after ten minutes.
    """

    def __init__(self, *, interval_seconds: float = 60, degraded_after: float = 180,
                 critical_after: float = 600) -> None:
        if not 0 < interval_seconds <= degraded_after <= critical_after:
            raise ValueError("require 0 < interval <= degraded_after <= critical_after")
        self.interval_seconds = interval_seconds
        self.degraded_after = degraded_after
        self.critical_after = critical_after
        self._states: dict[str, HeartbeatState] = {}

    def ingest(self, tenant_id: str, at: datetime | float, *, version: str | None = None,
               metrics: Mapping[str, object] | None = None) -> HeartbeatState:
        state = self._states.setdefault(tenant_id, HeartbeatState(tenant_id))
        state.last_seen_at = _epoch(at)
        state.version = version
        state.metrics = dict(metrics or {})
        # Keep the previous status until check() so recovery is observable.
        return state

    def check(self, tenant_id: str, now: datetime | float) -> dict[str, object]:
        state = self._states.get(tenant_id)
        if state is None or state.last_seen_at is None:
            return {"tenant_id": tenant_id, "status": "critical", "age_seconds": None,
                    "missed_intervals": None, "recovered": False}
        age = max(0.0, _epoch(now) - state.last_seen_at)
        if age >= self.critical_after:
            status = "critical"
        elif age >= self.degraded_after:
            status = "degraded"
        else:
            status = "ok"
        previous = state.status
        state.status = status
        return {
            "tenant_id": tenant_id, "status": status, "age_seconds": age,
            "missed_intervals": int(age // self.interval_seconds),
            "recovered": previous in {"degraded", "critical"} and status == "ok",
            "version": state.version, "metrics": dict(state.metrics),
        }

    def check_all(self, now: datetime | float) -> list[dict[str, object]]:
        return [self.check(tenant_id, now) for tenant_id in sorted(self._states)]


FEATURE_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "text_posting": ("bot_token_valid", "send_messages", "target_channels"),
    "vc_listening": ("vc_connect", "consent_role", "transcription_quota"),
    "memory": ("sql_writable",),
    "core_generation": ("core_reachable", "tenant_token_valid"),
}


def run_preflight(checks: Mapping[str, bool],
                  requirements: Mapping[str, Iterable[str]] = FEATURE_REQUIREMENTS) -> dict[str, object]:
    """Return missing checks and features that must be disabled.

    Unknown/missing checks are treated as failures, never as silent success.
    """
    missing = sorted({name for names in requirements.values() for name in names
                      if not checks.get(name, False)})
    disabled = sorted(feature for feature, names in requirements.items()
                      if any(not checks.get(name, False) for name in names))
    enabled = sorted(set(requirements) - set(disabled))
    return {"ok": not missing, "missing": missing,
            "enabled_features": enabled, "disabled_features": disabled}


@dataclass
class QueueItem:
    item_id: str
    payload: dict[str, object]
    attempts: int = 0
    next_attempt_at: float = 0.0
    last_error: str | None = None


class BackoffQueue:
    """Idempotent in-memory delivery queue with dead letters.

    Each due item is attempted independently, so one failing item cannot block
    later items.  Payloads should contain metadata/IDs, not conversation text.
    """

    def __init__(self, *, max_attempts: int = 4, base_backoff_seconds: float = 30,
                 max_backoff_seconds: float = 1800) -> None:
        if max_attempts < 1 or base_backoff_seconds <= 0:
            raise ValueError("max_attempts and base_backoff_seconds must be positive")
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self._pending: dict[str, QueueItem] = {}
        self._delivered: set[str] = set()
        self._dead: dict[str, QueueItem] = {}

    def enqueue(self, item_id: str, payload: Mapping[str, object] | None = None,
                *, now: datetime | float = 0) -> bool:
        if item_id in self._pending or item_id in self._delivered or item_id in self._dead:
            return False
        self._pending[item_id] = QueueItem(item_id, dict(payload or {}), next_attempt_at=_epoch(now))
        return True

    def process(self, now: datetime | float,
                sender: Callable[[QueueItem], None]) -> dict[str, list[str]]:
        now_epoch = _epoch(now)
        delivered: list[str] = []
        deferred: list[str] = []
        dead: list[str] = []
        for item in list(self._pending.values()):
            if item.next_attempt_at > now_epoch:
                continue
            item.attempts += 1
            try:
                sender(item)
            except Exception as exc:  # sender boundary: record and isolate failure
                item.last_error = f"{type(exc).__name__}: {exc}"
                if item.attempts >= self.max_attempts:
                    self._dead[item.item_id] = self._pending.pop(item.item_id)
                    dead.append(item.item_id)
                else:
                    delay = min(
                        self.max_backoff_seconds,
                        self.base_backoff_seconds * (2 ** (item.attempts - 1)),
                    )
                    item.next_attempt_at = now_epoch + delay
                    deferred.append(item.item_id)
            else:
                self._delivered.add(item.item_id)
                del self._pending[item.item_id]
                delivered.append(item.item_id)
        return {"delivered": delivered, "deferred": deferred, "dead_letter": dead}

    @property
    def pending(self) -> list[QueueItem]:
        return list(self._pending.values())

    @property
    def dead_letters(self) -> list[QueueItem]:
        return list(self._dead.values())

    def requeue_dead_letter(self, item_id: str, *, now: datetime | float = 0) -> bool:
        item = self._dead.pop(item_id, None)
        if item is None:
            return False
        item.attempts = 0
        item.last_error = None
        item.next_attempt_at = _epoch(now)
        self._pending[item_id] = item
        return True


@dataclass(frozen=True)
class PostEvent:
    at: float
    content_hash: str
    consent_violation_suspected: bool = False


class KillSwitch:
    """Latched runaway detector.  Reset always requires explicit human action."""

    def __init__(self, *, window_seconds: float = 60, max_posts_in_window: int = 5,
                 max_duplicate_posts: int = 3) -> None:
        self.window_seconds = window_seconds
        self.max_posts_in_window = max_posts_in_window
        self.max_duplicate_posts = max_duplicate_posts
        self.tripped = False
        self.reason: str | None = None
        self.tripped_at: float | None = None
        self._events: list[PostEvent] = []

    def record_post(self, at: datetime | float, content_hash: str, *,
                    consent_violation_suspected: bool = False) -> dict[str, object]:
        event = PostEvent(_epoch(at), content_hash, consent_violation_suspected)
        self._events.append(event)
        if not self.tripped:
            recent = [e for e in self._events if event.at - e.at <= self.window_seconds]
            duplicates = Counter(e.content_hash for e in recent)[content_hash]
            if consent_violation_suspected:
                self._trip(event.at, "consent_violation_suspected")
            elif len(recent) > self.max_posts_in_window:
                self._trip(event.at, "post_rate_exceeded")
            elif duplicates >= self.max_duplicate_posts:
                self._trip(event.at, "duplicate_posts")
        return self.status()

    def _trip(self, at: float, reason: str) -> None:
        self.tripped = True
        self.reason = reason
        self.tripped_at = at

    def status(self) -> dict[str, object]:
        return {"tripped": self.tripped, "reason": self.reason,
                "tripped_at": self.tripped_at, "requires_human_reset": self.tripped}

    def reset(self, *, actor: str, human_confirmed: bool) -> bool:
        if not actor.strip() or not human_confirmed:
            return False
        self.tripped = False
        self.reason = None
        self.tripped_at = None
        self._events.clear()
        return True


def daily_report(events: Iterable[Mapping[str, object]], *, date: str) -> dict[str, object]:
    """Aggregate metadata events for one date; conversation text is ignored."""
    selected = [e for e in events if str(e.get("date")) == date]
    kinds = Counter(str(e.get("kind", "unknown")) for e in selected)
    health_values = [str(e["health"]) for e in selected if e.get("health")]
    report: dict[str, object] = {
        "date": date,
        "posts": kinds["post"],
        "silences": kinds["silence"],
        "delivery_failures": kinds["delivery_failure"],
        "dead_letters": kinds["dead_letter"],
        "alerts": kinds["alert"],
        "cost_jpy": round(sum(float(e.get("cost_jpy", 0) or 0) for e in selected), 2),
        "health": health_values[-1] if health_values else "unknown",
        "event_counts": dict(sorted(kinds.items())),
    }
    report["markdown"] = "\n".join([
        f"# Daily observation report {date}", "",
        f"- Health: {report['health']}",
        f"- Posts / silences: {report['posts']} / {report['silences']}",
        f"- Delivery failures / dead letters: {report['delivery_failures']} / {report['dead_letters']}",
        f"- Alerts: {report['alerts']}",
        f"- Cost: ¥{report['cost_jpy']:,.2f}",
    ]) + "\n"
    return report
