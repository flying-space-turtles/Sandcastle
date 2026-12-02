from __future__ import annotations

import enum
from dataclasses import dataclass


class MatchState(str, enum.Enum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    FINISHED = "FINISHED"
    FAILED = "FAILED"


class RoundState(str, enum.Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class FlagState(str, enum.Enum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"


# Valid transitions for match states.
# Self-transitions are handled separately as idempotent no-ops.
VALID_TRANSITIONS = {
    MatchState.CREATED: {MatchState.RUNNING, MatchState.FAILED},
    MatchState.RUNNING: {MatchState.PAUSED, MatchState.FINISHED, MatchState.FAILED},
    MatchState.PAUSED: {MatchState.RUNNING, MatchState.FINISHED, MatchState.FAILED},
    MatchState.FINISHED: set(),
    MatchState.FAILED: set(),
}


def states_that_can_enter(target: MatchState) -> frozenset[MatchState]:
    """Return every state with a valid non-idempotent transition into ``target``."""
    return frozenset(state for state, targets in VALID_TRANSITIONS.items() if target in targets)


def validate_state_transition(current: str | MatchState, target: str | MatchState) -> MatchState:
    """Validate transition from current state to target state.

    Allows idempotent self-transitions. Raises ValueError if invalid.
    """
    try:
        curr_enum = MatchState(current)
    except ValueError:
        raise ValueError(f"Invalid current state: {current}")

    try:
        tgt_enum = MatchState(target)
    except ValueError:
        raise ValueError(f"Invalid target state: {target}")

    if curr_enum == tgt_enum:
        return tgt_enum

    if tgt_enum not in VALID_TRANSITIONS[curr_enum]:
        raise ValueError(
            f"Invalid match state transition from {curr_enum.value} to {tgt_enum.value}"
        )

    return tgt_enum


@dataclass
class Match:
    id: int
    status: MatchState
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: tuple) -> Match:
        return cls(
            id=row[0],
            status=MatchState(row[1]),
            created_at=row[2],
            updated_at=row[3],
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "match_id": self.id,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


# Column order shared by every query that reads a full round row.
ROUND_COLUMNS = (
    "id, match_id, round_number, status, started_at, deadline_at, "
    "completed_at, duration_seconds, error"
)


@dataclass(frozen=True)
class RoundRecord:
    id: int
    match_id: int
    round_number: int
    status: RoundState
    started_at: str
    deadline_at: str
    completed_at: str | None
    duration_seconds: int
    error: str | None

    @classmethod
    def from_row(cls, row: tuple) -> RoundRecord:
        return cls(
            id=row[0],
            match_id=row[1],
            round_number=row[2],
            status=RoundState(row[3]),
            started_at=row[4],
            deadline_at=row[5],
            completed_at=row[6],
            duration_seconds=row[7],
            error=row[8],
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "match_id": self.match_id,
            "round_number": self.round_number,
            "status": self.status.value,
            "started_at": self.started_at,
            "deadline_at": self.deadline_at,
            "completed_at": self.completed_at,
            "duration_seconds": self.duration_seconds,
            "error": self.error,
        }
