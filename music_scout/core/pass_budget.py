"""Pure pass-time budget planning for Music Scout pipeline execution.

Layer 0 — stdlib only, zero I/O, deterministic given wall-clock inputs.
"""
from __future__ import annotations

from dataclasses import dataclass

MIRROR_RESERVE_FRACTION = 0.15
MIRROR_RESERVE_MIN_S = 30.0
MIRROR_RESERVE_MAX_S = 60.0

LONG_PASS_THRESHOLD_S = 120.0
TAIL_RESERVE_FRACTION = 0.20
TAIL_RESERVE_MIN_S = 60.0
TAIL_RESERVE_MAX_S = 240.0
SHORT_PASS_TAIL_FRACTION = 0.35

SYNC_AND_MIRROR_MIN_HEADROOM_S = 60.0
SYNC_AND_MIRROR_MAX_FRACTION = 0.45

SYNC_MAX_BUDGET_S = 600.0
SYNC_MIN_BUDGET_S = 60.0
SYNC_MAX_REQUESTS = 40
SYNC_MIRROR_SHARE_CAP = 0.35


@dataclass(frozen=True)
class PassBudget:
    """Immutable deadline and reserve plan for a single pipeline pass."""

    started_ts: float
    deadline: float
    need_sync: bool
    need_artists: bool
    need_mirror: bool
    mirror_reserve_s: float
    tail_reserve_s: float
    hunt_deadline: float

    def remaining_s(self, now: float) -> float:
        return max(0.0, self.deadline - now)

    def sync_budget_s(self, now: float) -> float:
        step_mirror = (
            min(self.mirror_reserve_s, self.remaining_s(now) * SYNC_MIRROR_SHARE_CAP)
            if self.need_mirror
            else 0.0
        )
        return min(SYNC_MAX_BUDGET_S, max(0.0, self.deadline - step_mirror - now))

    def artists_deadline(self, now: float) -> float:
        if self.need_mirror:
            return max(now, self.deadline - self.mirror_reserve_s)
        return self.deadline


def plan_pass_budget(
    *,
    started_ts: float,
    pass_deadline_s: float,
    need_sync: bool,
    need_artists: bool,
    need_mirror: bool,
) -> PassBudget:
    """Compute tail reserves and phase deadlines for a pipeline pass."""
    span = max(0.0, float(pass_deadline_s))
    deadline = started_ts + span
    mirror_reserve = (
        min(
            MIRROR_RESERVE_MAX_S,
            max(MIRROR_RESERVE_MIN_S, span * MIRROR_RESERVE_FRACTION),
        )
        if need_mirror
        else 0.0
    )

    if any((need_sync, need_artists, need_mirror)):
        base_reserve = (
            min(
                TAIL_RESERVE_MAX_S,
                max(TAIL_RESERVE_MIN_S, span * TAIL_RESERVE_FRACTION),
            )
            if span >= LONG_PASS_THRESHOLD_S
            else span * SHORT_PASS_TAIL_FRACTION
        )
        if need_sync and need_mirror and span >= LONG_PASS_THRESHOLD_S:
            tail_reserve = min(
                span * SYNC_AND_MIRROR_MAX_FRACTION,
                max(base_reserve, SYNC_AND_MIRROR_MIN_HEADROOM_S + mirror_reserve),
            )
        else:
            tail_reserve = base_reserve
        hunt_deadline = max(started_ts, deadline - tail_reserve)
    else:
        tail_reserve = 0.0
        hunt_deadline = deadline

    return PassBudget(
        started_ts=started_ts,
        deadline=deadline,
        need_sync=need_sync,
        need_artists=need_artists,
        need_mirror=need_mirror,
        mirror_reserve_s=mirror_reserve,
        tail_reserve_s=tail_reserve,
        hunt_deadline=hunt_deadline,
    )


__all__ = [
    "LONG_PASS_THRESHOLD_S",
    "MIRROR_RESERVE_FRACTION",
    "MIRROR_RESERVE_MAX_S",
    "MIRROR_RESERVE_MIN_S",
    "SHORT_PASS_TAIL_FRACTION",
    "SYNC_AND_MIRROR_MAX_FRACTION",
    "SYNC_AND_MIRROR_MIN_HEADROOM_S",
    "SYNC_MAX_BUDGET_S",
    "SYNC_MAX_REQUESTS",
    "SYNC_MIN_BUDGET_S",
    "SYNC_MIRROR_SHARE_CAP",
    "TAIL_RESERVE_FRACTION",
    "TAIL_RESERVE_MAX_S",
    "TAIL_RESERVE_MIN_S",
    "PassBudget",
    "plan_pass_budget",
]
