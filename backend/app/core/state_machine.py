"""Pure transition table for RunState (master spec section 6.3). No I/O."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from app.core.enums import RunState
from app.core.errors import IllegalTransition

S = RunState

_STATIC: dict[RunState, frozenset[RunState]] = {
    S.IDLE: frozenset({S.INCEPTION, S.PREPARING, S.ABORTED}),
    S.INCEPTION: frozenset({S.AWAITING_DECISION, S.PREPARING, S.PAUSED, S.ABORTED}),
    S.AWAITING_DECISION: frozenset(),
    S.PREPARING: frozenset(
        {
            S.DISPATCHED,
            S.AWAITING_DECISION,
            S.BLOCKED_INFRA,
            S.HALTED_POLICY,
            S.PAUSED,
            S.COMPLETED,
            S.ABORTED,
        }
    ),
    S.DISPATCHED: frozenset({S.WORKING, S.BLOCKED_INFRA, S.PAUSED, S.ABORTED}),
    S.WORKING: frozenset({S.VERIFYING, S.HALTED_STALLED, S.BLOCKED_INFRA, S.PAUSED, S.ABORTED}),
    S.VERIFYING: frozenset(
        {
            S.AWAITING_APPROVAL,
            S.PREPARING,
            S.COMPLETED,
            S.DIAGNOSING,
            S.AWAITING_DECISION,
            S.BLOCKED_INFRA,
            S.HALTED_POLICY,
            S.PAUSED,
            S.ABORTED,
        }
    ),
    S.DIAGNOSING: frozenset({S.DISPATCHED, S.PREPARING, S.HALTED_MAX_ATTEMPTS, S.PAUSED, S.ABORTED}),
    S.AWAITING_APPROVAL: frozenset({S.PREPARING, S.COMPLETED, S.ABORTED}),
    S.PAUSED: frozenset(),
    S.BLOCKED_INFRA: frozenset({S.PREPARING, S.DISPATCHED, S.VERIFYING, S.ABORTED}),
    S.HALTED_MAX_ATTEMPTS: frozenset({S.PREPARING, S.ABORTED}),
    S.HALTED_STALLED: frozenset({S.PREPARING, S.ABORTED}),
    S.HALTED_POLICY: frozenset({S.PREPARING, S.ABORTED}),
    S.COMPLETED: frozenset(),
    S.ABORTED: frozenset(),
}

ALLOWED: Final[Mapping[RunState, frozenset[RunState]]] = MappingProxyType(_STATIC)
RESUMABLE_PAUSE: Final[frozenset[RunState]] = frozenset(
    {S.INCEPTION, S.PREPARING, S.DISPATCHED, S.WORKING, S.VERIFYING, S.DIAGNOSING}
)
RESUMABLE_DECISION: Final[frozenset[RunState]] = frozenset({S.INCEPTION, S.PREPARING, S.VERIFYING})
TERMINAL: Final[frozenset[RunState]] = frozenset({S.COMPLETED, S.ABORTED})
HALTED: Final[frozenset[RunState]] = frozenset({S.HALTED_MAX_ATTEMPTS, S.HALTED_STALLED, S.HALTED_POLICY})


def allowed_targets(src: RunState, previous: RunState | None = None) -> frozenset[RunState]:
    """Return every legal next state; `previous` is the state recorded before PAUSED/AWAITING_DECISION."""
    if src is S.PAUSED:
        targets = {S.ABORTED}
        if previous in RESUMABLE_PAUSE and previous is not None:
            targets.add(previous)
        return frozenset(targets)
    if src is S.AWAITING_DECISION:
        targets = {S.INCEPTION, S.PREPARING, S.ABORTED}
        if previous in RESUMABLE_DECISION and previous is not None:
            targets.add(previous)
        return frozenset(targets)
    return ALLOWED[src]


def validate_transition(src: RunState, dst: RunState, *, previous: RunState | None = None) -> None:
    """Raise IllegalTransition unless src -> dst is allowed."""
    if dst not in allowed_targets(src, previous):
        raise IllegalTransition(
            f"illegal transition {src.value} -> {dst.value}",
            details={"from": src.value, "to": dst.value, "previous": previous.value if previous else None},
        )


def is_terminal(state: RunState) -> bool:
    return state in TERMINAL


def is_halted(state: RunState) -> bool:
    return state in HALTED
