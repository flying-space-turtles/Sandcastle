"""Structured telemetry for Sandcastle match events.

Schema version: 1

Gameserver-emitted event types:
  round.started, round.completed, round.failed
  submission.accepted, submission.rejected
  match.state_changed

Forwarded bot-controller event types (any prefix allowed):
  bot.*

Checker operation details are already stored in checker_results; those rows
are included in the match export without duplicating them as telemetry events.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

EVENT_SCHEMA_VERSION = 1

ROUND_STARTED = "round.started"
ROUND_COMPLETED = "round.completed"
ROUND_FAILED = "round.failed"
SUBMISSION_ACCEPTED = "submission.accepted"
SUBMISSION_REJECTED = "submission.rejected"
MATCH_STATE_CHANGED = "match.state_changed"

_FLAG_RE = re.compile(r"FLAG\{[a-f0-9]{32}\}", re.IGNORECASE)
_REDACT_KEYS = frozenset(
    {
        "flag",
        "token",
        "password",
        "secret",
        "credential",
        "team_token",
        "submission_token",
        "operator_token",
        "master_secret",
        "checker_master_secret",
    }
)


def redact(obj: Any) -> Any:
    """Recursively scrub sensitive values before persistence."""
    if isinstance(obj, dict):
        return {k: "<redacted>" if k in _REDACT_KEYS else redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return _FLAG_RE.sub("FLAG{<redacted>}", obj)
    return obj


def emit(
    conn: sqlite3.Connection,
    event_type: str,
    source: str,
    *,
    match_id: int | None = None,
    round_number: int | None = None,
    team_id: int | None = None,
    payload: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> int:
    """Insert one telemetry event; caller is responsible for commit."""
    payload_json = json.dumps(redact(payload or {}), sort_keys=True, separators=(",", ":"))
    cursor = conn.execute(
        """
        INSERT INTO telemetry_events (
            schema_version, event_type, source,
            match_id, round_number, team_id,
            payload_json, correlation_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            EVENT_SCHEMA_VERSION,
            event_type,
            source,
            match_id,
            round_number,
            team_id,
            payload_json,
            correlation_id,
        ),
    )
    return int(cursor.lastrowid)


def emit_safe(
    db_path: str,
    event_type: str,
    source: str,
    **kwargs: Any,
) -> None:
    """Fire-and-forget telemetry emit. Opens its own connection; never raises."""
    try:
        import db as _db

        with _db.connect(db_path) as conn:
            emit(conn, event_type, source, **kwargs)
    except Exception:
        pass


def export_match(conn: sqlite3.Connection, match_id: int) -> list[dict[str, Any]]:
    """Return all telemetry events for a match, ordered by insertion time."""
    rows = conn.execute(
        """
        SELECT id, schema_version, event_type, source,
               match_id, round_number, team_id,
               payload_json, correlation_id, created_at
        FROM telemetry_events
        WHERE match_id = ?
        ORDER BY id ASC
        """,
        (match_id,),
    ).fetchall()
    return [
        {
            "id": row[0],
            "schema_version": row[1],
            "event_type": row[2],
            "source": row[3],
            "match_id": row[4],
            "round_number": row[5],
            "team_id": row[6],
            "payload": json.loads(row[7]),
            "correlation_id": row[8],
            "created_at": row[9],
        }
        for row in rows
    ]


def compute_metrics(conn: sqlite3.Connection, match_id: int) -> dict[str, Any]:
    """Per-team match metrics derived from game tables and telemetry events."""
    teams = conn.execute(
        """
        SELECT id, name FROM teams
        WHERE active = 1
           OR id IN (SELECT team_id FROM score_events WHERE match_id = ?)
           OR id IN (SELECT team_id FROM checker_results WHERE match_id = ?)
        ORDER BY id
        """,
        (match_id, match_id),
    ).fetchall()

    points: dict[tuple[int, str], tuple[float, int]] = {
        (int(team_id), str(event_type)): (float(total), int(count))
        for team_id, event_type, total, count in conn.execute(
            """
            SELECT team_id, event_type, COALESCE(SUM(points), 0.0), COUNT(*)
            FROM score_events WHERE match_id = ?
            GROUP BY team_id, event_type
            """,
            (match_id,),
        )
    }
    checks: dict[int, tuple[int, int]] = {
        int(team_id): (int(total), int(up))
        for team_id, total, up in conn.execute(
            """
            SELECT team_id, COUNT(*), SUM(CASE WHEN status = 'UP' THEN 1 ELSE 0 END)
            FROM checker_results WHERE match_id = ?
            GROUP BY team_id
            """,
            (match_id,),
        )
    }
    bots: dict[int, tuple[int, int]] = {
        int(team_id): (int(actions), int(errors))
        for team_id, actions, errors in conn.execute(
            """
            SELECT team_id,
                   SUM(CASE WHEN event_type = 'bot.action.completed' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN json_extract(payload_json, '$.status') = 'error'
                            THEN 1 ELSE 0 END)
            FROM telemetry_events
            WHERE match_id = ? AND team_id IS NOT NULL
            GROUP BY team_id
            """,
            (match_id,),
        )
    }

    teams_out: dict[str, Any] = {}
    for team_id, team_name in teams:
        attack_points, flags_captured = points.get((team_id, "ATTACK"), (0.0, 0))
        defense_points, _ = points.get((team_id, "DEFENSE"), (0.0, 0))
        sla_points, _ = points.get((team_id, "SLA"), (0.0, 0))
        checker_total, checker_up = checks.get(team_id, (0, 0))
        bot_actions, bot_errors = bots.get(team_id, (0, 0))
        teams_out[str(team_id)] = {
            "team_id": team_id,
            "team_name": team_name,
            "total_points": float(attack_points + defense_points + sla_points),
            "attack_points": float(attack_points),
            "defense_points": float(defense_points),
            "sla_points": float(sla_points),
            "flags_captured": flags_captured,
            "checker_sla_rate": (
                round(checker_up / checker_total, 4) if checker_total > 0 else None
            ),
            "bot_actions_completed": bot_actions,
            "bot_errors": bot_errors,
        }

    return {"match_id": match_id, "teams": teams_out}
