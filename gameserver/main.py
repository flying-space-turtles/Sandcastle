#!/usr/bin/env python3
"""
main.py — Minimal gameserver HTTP API for the Sandcastle Attack & Defense CTF.
================================================================================

Every path also answers with an ``/api`` prefix (used by the visualizer proxy).
Routes marked * require the operator Bearer token. Errors share one shape:
``{"code": "<MACHINE_CODE>", "error": "<human message>"}``.

  - GET  /health                → Liveness and database connectivity checks
  - GET  /match                 → Current match status
  - GET  /teams, /services      → Registered teams/services (with ``active`` flag)
  - GET  /rounds/current        → Latest persisted round
  - GET  /standings             → Current deterministic standings
  - GET  /rounds/{number}/scores → Per-round score breakdown
  - GET  /dashboard             → Authoritative operator-console snapshot
  - GET  /telemetry/export *    → Telemetry events for ?match_id=N
  - GET  /telemetry/metrics *   → Per-team metrics for ?match_id=N
  - POST /flags/submit          → Authenticated flag submission (team token)
  - POST /match/state *         → Transition to {"status": ...} (validated, idempotent)
  - POST /match/start|pause|resume|finish * → Named match transitions
  - POST /match/restart *       → Reset a finished or failed match to CREATED
  - POST /rounds/step *         → Run one round while paused
  - POST /telemetry/ingest *    → Store forwarded telemetry events
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import ParseResult, parse_qs, urlparse

import db
import telemetry
from models import Match, MatchState
from scoring import (
    TIEBREAKER,
    ensure_score_events,
    get_scoring_policy,
    reconcile_score_events,
    standings_from_events,
)
from submissions import (
    SubmissionCode,
    TeamRateLimiter,
    authenticate_team,
    record_submission,
)
from tick_engine import OperatorStateError, RoundEngineError, TickEngine, build_tick_engine


logger = logging.getLogger("sandcastle.gameserver")

ALLOWED_ORIGINS = re.compile(r"^https?://localhost(:\d+)?$")

SUBMISSION_HTTP_STATUS = {
    SubmissionCode.ACCEPTED: 201,
    SubmissionCode.DUPLICATE: 409,
    SubmissionCode.SELF_OWNED: 403,
    SubmissionCode.EXPIRED: 410,
    SubmissionCode.MALFORMED: 400,
    SubmissionCode.UNKNOWN: 404,
}

MATCH_ACTION_TARGETS = {
    "start": MatchState.RUNNING,
    "resume": MatchState.RUNNING,
    "pause": MatchState.PAUSED,
    "finish": MatchState.FINISHED,
}

CHECKER_STATUS_PRIORITY = {"DOWN": 4, "CORRUPT": 3, "MUMBLE": 2, "UP": 1}


@dataclass(frozen=True)
class Route:
    method: str
    pattern: re.Pattern[str]
    handler: str
    operator: bool = False


def _route(method: str, path: str, handler: str, *, operator: bool = False) -> Route:
    return Route(method, re.compile(path), handler, operator)


# Paths are matched after an optional leading "/api" is stripped, so every
# endpoint answers both with and without the prefix the visualizer proxy uses.
ROUTES: tuple[Route, ...] = (
    _route("GET", r"/health", "_get_health"),
    _route("GET", r"/match", "_get_match"),
    _route("GET", r"/teams", "_get_teams"),
    _route("GET", r"/services", "_get_services"),
    _route("GET", r"/rounds/current", "_get_current_round"),
    _route("GET", r"/standings", "_get_standings"),
    _route("GET", r"/dashboard", "_get_dashboard"),
    _route("GET", r"/rounds/(?P<round_number>\d+)/scores", "_get_round_scores"),
    _route("GET", r"/telemetry/export", "_get_telemetry_export", operator=True),
    _route("GET", r"/telemetry/metrics", "_get_telemetry_metrics", operator=True),
    _route("POST", r"/flags/submit", "_post_flag_submission"),
    _route("POST", r"/match/restart", "_post_match_restart", operator=True),
    _route("POST", r"/match/state", "_post_match_state", operator=True),
    _route(
        "POST",
        r"/match/(?P<action>start|pause|resume|finish)",
        "_post_match_action",
        operator=True,
    ),
    _route("POST", r"/rounds/step", "_post_round_step", operator=True),
    _route("POST", r"/telemetry/ingest", "_post_telemetry_ingest", operator=True),
)


def normalize_path(raw_path: str) -> str:
    path = raw_path.rstrip("/") or "/"
    if path == "/api" or path.startswith("/api/"):
        path = path[len("/api") :] or "/"
    return path


def _emit_submission(result: Any, team_id: int) -> None:
    event = (
        telemetry.SUBMISSION_ACCEPTED
        if result.code is SubmissionCode.ACCEPTED
        else telemetry.SUBMISSION_REJECTED
    )
    telemetry.emit_safe(
        db.get_db_path(),
        event,
        "gameserver",
        team_id=team_id,
        payload={"code": result.code.value, "submission_id": result.submission_id},
    )


class GameserverAPIHandler(BaseHTTPRequestHandler):
    tick_engine: TickEngine | None = None
    operator_token = ""
    submission_rate_limiter = TeamRateLimiter(limit=60, window_seconds=60)
    max_request_body_bytes = 64 * 1024

    def log_message(self, fmt: str, *args: Any) -> None:
        # Silence default access logging to keep stdout clean
        pass

    # ── response helpers ────────────────────────────────────────────────────

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if ALLOWED_ORIGINS.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Vary", "Origin")

    def _json(
        self,
        code: int,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        """The one error shape: a stable machine ``code`` and a human ``error``."""
        self._json(status, {"code": code, "error": message, **extra}, headers)

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return {}
        if length <= 0 or length > self.max_request_body_bytes:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
            return body if isinstance(body, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _bearer_token(self) -> str | None:
        authorization = self.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if separator and scheme.lower() == "bearer" and token and " " not in token:
            return token
        return None

    def _require_operator(self) -> bool:
        token = self._bearer_token()
        if (
            not self.operator_token
            or token is None
            or not hmac.compare_digest(token, self.operator_token)
        ):
            self._error(
                401,
                "OPERATOR_UNAUTHORIZED",
                "operator credential required",
                {"WWW-Authenticate": "Bearer"},
            )
            return False
        return True

    # ── dispatch ────────────────────────────────────────────────────────────

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = normalize_path(parsed.path)
        for route in ROUTES:
            if route.method != method:
                continue
            match = route.pattern.fullmatch(path)
            if match is None:
                continue
            if route.operator and not self._require_operator():
                return
            handler: Callable[..., None] = getattr(self, route.handler)
            try:
                handler(parsed, **match.groupdict())
            except Exception:  # noqa: BLE001 - HTTP boundary; never leak internals
                logger.exception("%s %s failed", method, path)
                self._error(500, "INTERNAL_ERROR", "internal server error")
            return
        self._error(404, "NOT_FOUND", "not found")

    # ── read endpoints ──────────────────────────────────────────────────────

    def _get_health(self, _parsed: ParseResult) -> None:
        if db.check_db_readiness():
            self._json(200, {"status": "UP", "database": "connected"})
        else:
            self._json(503, {"status": "DOWN", "database": "disconnected"})

    def _get_match(self, _parsed: ParseResult) -> None:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT id, status, created_at, updated_at FROM matches WHERE id = 1"
            ).fetchone()
        if row is None:
            self._error(404, "MATCH_NOT_FOUND", "match not found")
            return
        self._json(200, Match.from_row(row).as_dict())

    def _get_teams(self, _parsed: ParseResult) -> None:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, ip_address, active FROM teams ORDER BY id ASC"
            ).fetchall()
        teams = [
            {"id": row[0], "name": row[1], "ip_address": row[2], "active": bool(row[3])}
            for row in rows
        ]
        self._json(200, {"teams": teams})

    def _get_services(self, _parsed: ParseResult) -> None:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, port, active FROM services ORDER BY id ASC"
            ).fetchall()
        services = [
            {"id": row[0], "name": row[1], "port": row[2], "active": bool(row[3])} for row in rows
        ]
        self._json(200, {"services": services})

    def _get_current_round(self, _parsed: ParseResult) -> None:
        with db.connect() as conn:
            record = db.latest_round(conn, match_id=1)
        if record is None:
            self._error(404, "ROUND_NOT_FOUND", "no rounds have started")
            return
        self._json(200, record.as_dict())

    def _get_standings(self, _parsed: ParseResult) -> None:
        self._scores()

    def _get_round_scores(self, _parsed: ParseResult, round_number: str) -> None:
        self._scores(int(round_number))

    def _get_dashboard(self, _parsed: ParseResult) -> None:
        self._dashboard()

    def _dashboard(self) -> None:
        with db.connect() as conn:
            match_row = conn.execute(
                "SELECT id, status, created_at, updated_at FROM matches WHERE id = 1"
            ).fetchone()
            if match_row is None:
                self._error(404, "MATCH_NOT_FOUND", "match not found")
                return

            current_round = db.latest_round(conn, match_id=1)
            round_number = current_round.round_number if current_round is not None else None

            ensure_score_events(conn, match_id=1)
            policy = get_scoring_policy(conn, match_id=1)
            standings = standings_from_events(conn, match_id=1)
            service_rows = conn.execute(
                """
                SELECT
                    t.id, t.name, s.id, s.name, s.port,
                    cr.operation, cr.status, cr.message, cr.duration_ms,
                    cr.created_at
                FROM teams t
                CROSS JOIN services s
                LEFT JOIN checker_results cr
                  ON cr.team_id = t.id
                 AND cr.service_id = s.id
                 AND cr.match_id = 1
                 AND cr.round_number = ?
                WHERE t.active = 1 AND s.active = 1
                ORDER BY t.id, s.id, cr.operation
                """,
                (round_number if round_number is not None else -1,),
            ).fetchall()

        services: dict[tuple[int, int], dict[str, Any]] = {}
        for row in service_rows:
            service = services.setdefault(
                (int(row[0]), int(row[2])),
                {
                    "team_id": int(row[0]),
                    "team_name": str(row[1]),
                    "service_id": int(row[2]),
                    "service_name": str(row[3]),
                    "port": int(row[4]),
                    "round_number": round_number,
                    "status": "PENDING",
                    "operations": {},
                    "last_checked_at": None,
                },
            )
            if row[5] is None:
                continue
            service["operations"][str(row[5])] = {
                "status": str(row[6]),
                "message": str(row[7]),
                "duration_ms": int(row[8]),
                "created_at": str(row[9]),
            }
            service["last_checked_at"] = str(row[9])

        for service in services.values():
            statuses = [operation["status"] for operation in service["operations"].values()]
            if statuses:
                service["status"] = max(
                    statuses,
                    key=lambda status: CHECKER_STATUS_PRIORITY.get(status, 0),
                )

        self._json(
            200,
            {
                "match": Match.from_row(match_row).as_dict(),
                "round": current_round.as_dict() if current_round is not None else None,
                "policy": policy.as_dict(),
                "standings": standings,
                "services": list(services.values()),
            },
        )

    def _scores(self, round_number: int | None = None) -> None:
        with db.connect() as conn:
            if round_number is not None:
                exists = conn.execute(
                    "SELECT 1 FROM rounds WHERE match_id = 1 AND round_number = ?",
                    (round_number,),
                ).fetchone()
                if exists is None:
                    self._error(
                        404,
                        "ROUND_NOT_FOUND",
                        f"round {round_number} does not exist",
                        round_number=round_number,
                    )
                    return
            ensure_score_events(conn, match_id=1)
            policy = get_scoring_policy(conn, match_id=1)
            standings = standings_from_events(conn, match_id=1, round_number=round_number)
        body: dict[str, object] = {
            "match_id": 1,
            "policy": policy.as_dict(),
            "tiebreaker": list(TIEBREAKER),
            "standings": standings,
        }
        if round_number is not None:
            body["round_number"] = round_number
        self._json(200, body)

    def _match_id_query(self, parsed: ParseResult) -> int | None:
        values = parse_qs(parsed.query).get("match_id", [])
        if not values or not values[0].isdigit():
            self._error(400, "MATCH_ID_REQUIRED", "match_id query param required")
            return None
        return int(values[0])

    def _get_telemetry_export(self, parsed: ParseResult) -> None:
        match_id = self._match_id_query(parsed)
        if match_id is None:
            return
        with db.connect() as conn:
            events = telemetry.export_match(conn, match_id)
        self._json(200, {"match_id": match_id, "event_count": len(events), "events": events})

    def _get_telemetry_metrics(self, parsed: ParseResult) -> None:
        match_id = self._match_id_query(parsed)
        if match_id is None:
            return
        with db.connect() as conn:
            metrics = telemetry.compute_metrics(conn, match_id)
        self._json(200, metrics)

    # ── write endpoints ─────────────────────────────────────────────────────

    def _post_flag_submission(self, _parsed: ParseResult) -> None:
        body = self._read_body()
        team_id = body.get("team_id")
        token = self._bearer_token()
        try:
            authenticated = token is not None and authenticate_team(team_id, token)
        except Exception:  # noqa: BLE001 - do not disclose authentication storage errors
            logger.exception("team authentication failed")
            self._json(500, {"code": SubmissionCode.INTERNAL_ERROR.value, "accepted": False})
            return
        if not authenticated:
            self._json(
                401,
                {"code": SubmissionCode.UNAUTHORIZED.value, "accepted": False},
                {"WWW-Authenticate": "Bearer"},
            )
            return

        rate_limit = self.submission_rate_limiter.check(team_id)
        if not rate_limit.allowed:
            self._json(
                429,
                {"code": SubmissionCode.RATE_LIMITED.value, "accepted": False},
                {"Retry-After": str(rate_limit.retry_after_seconds)},
            )
            return

        try:
            result = record_submission(team_id, body.get("flag"))
        except Exception:  # noqa: BLE001 - keep database details out of API responses
            logger.exception("flag submission failed")
            self._json(500, {"code": SubmissionCode.INTERNAL_ERROR.value, "accepted": False})
            return

        _emit_submission(result, team_id)
        self._json(SUBMISSION_HTTP_STATUS[result.code], result.as_dict())

    def _post_match_restart(self, _parsed: ParseResult) -> None:
        try:
            if self.tick_engine is not None:
                match_row = self.tick_engine.restart_match()
            else:
                with db.connect() as conn:
                    match_row = db.restart_match(conn)
        except LookupError as exc:
            self._error(404, "MATCH_NOT_FOUND", str(exc))
            return
        except ValueError as exc:
            self._error(409, "INVALID_MATCH_STATE", str(exc))
            return
        self.submission_rate_limiter.reset()
        self._json(200, Match.from_row(match_row).as_dict())

    def _post_match_state(self, _parsed: ParseResult) -> None:
        target = self._read_body().get("status")
        if not target:
            self._error(400, "STATUS_REQUIRED", "status field is required")
            return
        self._transition(target)

    def _post_match_action(self, _parsed: ParseResult, action: str) -> None:
        self._transition(MATCH_ACTION_TARGETS[action])

    def _transition(self, target: str | MatchState) -> None:
        try:
            if self.tick_engine is not None:
                result = self.tick_engine.transition(target)
            else:
                with db.connect() as conn:
                    result = db.transition_match(conn, target)
                if result.changed:
                    telemetry.emit_safe(
                        db.get_db_path(),
                        telemetry.MATCH_STATE_CHANGED,
                        "gameserver",
                        match_id=1,
                        payload={"from": result.previous.value, "to": result.match.status.value},
                    )
        except LookupError as exc:
            self._error(404, "MATCH_NOT_FOUND", str(exc))
            return
        except db.MatchTransitionConflict as exc:
            self._error(409, "MATCH_STATE_CONFLICT", str(exc))
            return
        except ValueError as exc:
            self._error(400, "INVALID_TRANSITION", str(exc))
            return
        self._json(200, result.match.as_dict())

    def _post_round_step(self, _parsed: ParseResult) -> None:
        if self.tick_engine is None:
            self._error(503, "ROUND_ENGINE_UNAVAILABLE", "round engine is not configured")
            return
        try:
            record = self.tick_engine.single_step()
        except OperatorStateError as exc:
            self._error(409, "INVALID_MATCH_STATE", str(exc))
            return
        except RoundEngineError as exc:
            self._error(500, "ROUND_FAILED", str(exc))
            return
        self._json(200, {"round": record.as_dict()})

    def _post_telemetry_ingest(self, _parsed: ParseResult) -> None:
        events = self._read_body().get("events")
        if not isinstance(events, list):
            self._error(400, "EVENTS_REQUIRED", "body must contain an 'events' list")
            return
        ingested = 0
        with db.connect() as conn, db.transaction(conn):
            for event in events:
                if not isinstance(event, dict):
                    continue
                event_type = event.get("event_type")
                if not isinstance(event_type, str) or not event_type:
                    continue
                match_id = event.get("match_id")
                round_number = event.get("round_number")
                team_id = event.get("team_id")
                payload = event.get("payload")
                correlation_id = event.get("correlation_id")
                telemetry.emit(
                    conn,
                    event_type,
                    event.get("source", "external"),
                    match_id=match_id if isinstance(match_id, int) else None,
                    round_number=round_number if isinstance(round_number, int) else None,
                    team_id=team_id if isinstance(team_id, int) else None,
                    payload=payload if isinstance(payload, dict) else {},
                    correlation_id=str(correlation_id) if correlation_id else None,
                )
                ingested += 1
        self._json(200, {"ingested": ingested})


def prepare_database(config_file: str) -> db.RegistrySyncResult:
    """Migrate the schema, sync the registry and repair the score journal.

    Raises on a schema or registry problem so the process exits loudly instead
    of serving a half-configured arena.
    """
    with db.connect() as conn:
        db.initialize_schema(conn)
    with db.connect() as conn:
        result = db.sync_registry(conn, config_file)
    try:
        with db.connect() as conn:
            repaired = reconcile_score_events(conn, match_id=1)
        if repaired:
            print(f"[*] Repaired {repaired} missing score event(s).")
    except Exception:  # noqa: BLE001 - scoring is replayable; startup can continue
        logger.exception("startup score reconciliation failed")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Sandcastle Gameserver API")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument(
        "--host", type=str, default="0.0.0.0", help="Interface to bind to (default: 0.0.0.0)"
    )
    args = parser.parse_args()

    # 1. Migrate the schema and sync teams/services with the current configuration.
    config_file = db.get_config_path()
    print(f"[*] Initializing database and registry from config path: {config_file}")
    try:
        registry = prepare_database(config_file)
    except Exception as exc:
        print(f"[!] Gameserver startup failed: {exc}", file=sys.stderr)
        sys.exit(1)
    print(
        f"[+] Schema v{db.SCHEMA_VERSION}; active teams: "
        f"{', '.join(map(str, registry.active_team_ids))}; service: {registry.service_name}"
    )
    if registry.inactive_team_ids:
        print(
            "[*] Deactivated teams kept for history: "
            f"{', '.join(map(str, registry.inactive_team_ids))}"
        )

    config = db.parse_arena_config(config_file)
    GameserverAPIHandler.submission_rate_limiter = TeamRateLimiter(
        limit=int(config.get("ARENA_SUBMISSION_RATE_LIMIT", "60")),
        window_seconds=int(config.get("ARENA_SUBMISSION_RATE_WINDOW_SECONDS", "60")),
    )
    GameserverAPIHandler.operator_token = os.environ.get("GAMESERVER_OPERATOR_TOKEN") or config.get(
        "ARENA_OPERATOR_TOKEN", ""
    )
    if len(GameserverAPIHandler.operator_token) < 24:
        print(
            "[!] Gameserver operator token must contain at least 24 characters",
            file=sys.stderr,
        )
        sys.exit(1)

    # 2. Start the persisted round scheduler.
    try:
        tick_engine = build_tick_engine()
    except Exception as e:
        print(f"[!] Round engine initialization failed: {e}", file=sys.stderr)
        sys.exit(1)
    GameserverAPIHandler.tick_engine = tick_engine
    scheduler_stop = threading.Event()
    scheduler = threading.Thread(
        target=tick_engine.run_forever,
        args=(scheduler_stop,),
        name="round-scheduler",
        daemon=True,
    )
    scheduler.start()

    # 3. Start HTTP server
    server = ThreadingHTTPServer((args.host, args.port), GameserverAPIHandler)
    print(f"[*] Gameserver API listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Shutting down gameserver")
    finally:
        scheduler_stop.set()
        scheduler.join(timeout=2)
        server.server_close()


if __name__ == "__main__":
    main()
