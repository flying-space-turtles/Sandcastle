#!/usr/bin/env python3
"""SC-023: gameserver database and match-state reliability."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gameserver"))

import db
import main
from models import MatchState, RoundRecord, RoundState
from scoring import score_events_missing, standings_from_events
from security import hash_team_token
from submissions import authenticate_team
from tick_engine import FilesystemCheckerProvider, RoundEngineConfig, TickEngine


def write_config(path: str, team_count: int | str, **extra: str) -> None:
    values = {
        "ARENA_TEAM_COUNT": str(team_count),
        "ARENA_SERVICE_PORT": "8080",
        "ARENA_CTF_SUBNET": "10.10.0.0/16",
        "ARENA_SERVICE_TEMPLATE": "services/example-vuln",
        "ARENA_TEAM_TOKEN_PATTERN": "test-team{team}-submission-token",
        **extra,
    }
    with open(path, "w", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


class TempDatabaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sandcastle-sc023-")
        self.db_path = os.path.join(self.tmp, "gameserver.db")
        self.config_path = os.path.join(self.tmp, "arena.env")
        with db.connect(self.db_path) as conn:
            db.initialize_schema(conn)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sync(self, team_count: int | str, **extra: str) -> db.RegistrySyncResult:
        write_config(self.config_path, team_count, **extra)
        with db.connect(self.db_path) as conn:
            return db.sync_registry(conn, self.config_path)

    def assert_writable_now(self) -> None:
        """A second connection must get the write lock without waiting."""
        conn = sqlite3.connect(self.db_path, timeout=0.2, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE matches SET updated_at = CURRENT_TIMESTAMP WHERE id = 1")
            conn.execute("COMMIT")
        finally:
            conn.close()

    def add_history(self, *, scored_team: int, attacker_team: int) -> None:
        """Rows that used to make DELETE FROM teams fail with a FOREIGN KEY error."""
        with db.connect(self.db_path) as conn, db.transaction(conn):
            conn.execute(
                """
                INSERT INTO rounds (match_id, round_number, status, started_at,
                                    deadline_at, completed_at, duration_seconds)
                VALUES (1, 1, 'COMPLETED', '2026-01-01T00:00:00Z',
                        '2026-01-01T00:02:00Z', '2026-01-01T00:02:00Z', 120)
                """
            )
            conn.execute(
                """
                INSERT INTO flags (flag, match_id, team_id, service_id, round_number,
                                   target_host, service_name, service_port, status,
                                   expires_after_round, created_at)
                VALUES ('FLAG{aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}', 1, 1, 1, 1,
                        '10.10.1.3', 'example-vuln', 8080, 'ACTIVE', 9,
                        '2026-01-01T00:00:00Z')
                """
            )
            submission_id = conn.execute(
                """
                INSERT INTO submissions (flag, attacker_id, status)
                VALUES ('FLAG{aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}', ?, 'ACCEPTED')
                """,
                (attacker_team,),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO score_events (match_id, team_id, round_number, event_type,
                                          points, details, submission_id)
                VALUES (1, ?, 1, 'ATTACK', 10.0, '{}', ?)
                """,
                (attacker_team, submission_id),
            )
            conn.execute(
                """
                INSERT INTO score_events (match_id, team_id, round_number, event_type,
                                          points, details)
                VALUES (1, ?, 1, 'SLA', 1.0, '{}')
                """,
                (scored_team,),
            )


class TransactionTest(TempDatabaseCase):
    def test_exception_inside_transaction_rolls_back_and_releases_the_lock(self) -> None:
        with db.connect(self.db_path) as conn:
            with self.assertRaises(RuntimeError):
                with db.transaction(conn):
                    conn.execute("UPDATE matches SET status = 'RUNNING' WHERE id = 1")
                    raise RuntimeError("boom")
            self.assertFalse(conn.in_transaction)
            status = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
        self.assertEqual(status, "CREATED")
        self.assert_writable_now()

    def test_failure_midway_through_registry_sync_leaves_no_partial_write_or_lock(self) -> None:
        self.sync(2)
        write_config(self.config_path, 4)
        calls = {"count": 0}

        def flaky_hash(token: str) -> str:
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("hashing failed after the first team was written")
            return hash_team_token(token)

        # Leave the connection open on purpose, like the original startup bug.
        conn = db.get_db_connection(self.db_path)
        try:
            with mock.patch("db.hash_team_token", side_effect=flaky_hash):
                with self.assertRaises(RuntimeError):
                    db.sync_registry(conn, self.config_path)
            self.assertFalse(conn.in_transaction)
            self.assert_writable_now()
            count = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
            self.assertEqual(count, 2)
        finally:
            conn.close()

    def test_nested_transaction_is_a_savepoint(self) -> None:
        with db.connect(self.db_path) as conn:
            with db.transaction(conn):
                conn.execute("UPDATE matches SET status = 'RUNNING' WHERE id = 1")
                with self.assertRaises(ValueError):
                    with db.transaction(conn):
                        conn.execute("UPDATE matches SET status = 'PAUSED' WHERE id = 1")
                        raise ValueError("inner failure")
                self.assertTrue(conn.in_transaction)
            status = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
        self.assertEqual(status, "RUNNING")

    def test_connect_rolls_back_a_forgotten_transaction(self) -> None:
        with db.connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE matches SET status = 'RUNNING' WHERE id = 1")
        self.assert_writable_now()
        with db.connect(self.db_path) as conn:
            status = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
        self.assertEqual(status, "CREATED")


class RegistrySyncTest(TempDatabaseCase):
    def test_lowering_team_count_after_a_match_keeps_history(self) -> None:
        """Replays the incident: 6 teams with history, config lowered to 2."""
        self.sync(6)
        self.add_history(scored_team=5, attacker_team=6)

        result = self.sync(2)

        self.assertEqual(result.active_team_ids, (1, 2))
        self.assertEqual(result.inactive_team_ids, (3, 4, 5, 6))
        self.assert_writable_now()
        with db.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM score_events").fetchone()[0], 2)
            standing_ids = [row["team_id"] for row in standings_from_events(conn)]
        # Active teams plus deactivated teams that already scored in this match.
        self.assertEqual(sorted(standing_ids), [1, 2, 5, 6])
        self.assertFalse(authenticate_team(6, "test-team6-submission-token", self.db_path))
        self.assertTrue(authenticate_team(2, "test-team2-submission-token", self.db_path))

    def test_rounds_only_target_active_teams_and_services(self) -> None:
        self.sync(4)
        self.sync(2, ARENA_SERVICE_TEMPLATE="services/other-service")
        engine = TickEngine(
            db_path=self.db_path,
            config=RoundEngineConfig(duration_seconds=60, flag_expiry_rounds=3),
            plugin_provider=lambda name: None,  # type: ignore[arg-type,return-value]
            checker_master_secret="test-secret",
        )
        with db.connect(self.db_path) as conn:
            db.transition_match(conn, MatchState.RUNNING)
        engine.start_round()
        with db.connect(self.db_path) as conn:
            targets = conn.execute(
                "SELECT team_id, service_name FROM flags ORDER BY team_id"
            ).fetchall()
            services = conn.execute("SELECT name, active FROM services ORDER BY id").fetchall()
        self.assertEqual(targets, [(1, "other-service"), (2, "other-service")])
        self.assertEqual(services, [("example-vuln", 0), ("other-service", 1)])

    def test_missing_or_invalid_config_fails_loudly(self) -> None:
        with db.connect(self.db_path) as conn:
            with self.assertRaises(db.RegistryConfigError):
                db.sync_registry(conn, os.path.join(self.tmp, "missing.env"))
        for bad_count in ("", "zero", "0", "251"):
            with self.subTest(team_count=bad_count):
                write_config(self.config_path, bad_count)
                with db.connect(self.db_path) as conn:
                    with self.assertRaises(db.RegistryConfigError):
                        db.sync_registry(conn, self.config_path)
        write_config(self.config_path, 2, ARENA_CTF_SUBNET="10.10.0.0/24")
        with db.connect(self.db_path) as conn:
            with self.assertRaises(db.RegistryConfigError):
                db.sync_registry(conn, self.config_path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0], 0)


class MatchStateTest(TempDatabaseCase):
    def _engine(self) -> TickEngine:
        return TickEngine(
            db_path=self.db_path,
            config=RoundEngineConfig(duration_seconds=60, flag_expiry_rounds=3),
            plugin_provider=lambda name: None,  # type: ignore[arg-type,return-value]
            checker_master_secret="test-secret",
        )

    def test_scheduler_failure_never_overwrites_an_operator_finish(self) -> None:
        self.sync(2)
        with db.connect(self.db_path) as conn:
            db.transition_match(conn, MatchState.RUNNING)
        engine = self._engine()
        record = engine.start_round()
        with db.connect(self.db_path) as conn:
            db.transition_match(conn, MatchState.FINISHED)

        engine._fail_round(record, RuntimeError("checker journal broke"))

        with db.connect(self.db_path) as conn:
            match_status = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
            round_status = conn.execute(
                "SELECT status FROM rounds WHERE id = ?", (record.id,)
            ).fetchone()[0]
        self.assertEqual(match_status, "FINISHED")
        self.assertEqual(round_status, "FAILED")

    def test_scheduler_failure_fails_a_live_match(self) -> None:
        self.sync(2)
        with db.connect(self.db_path) as conn:
            db.transition_match(conn, MatchState.RUNNING)
        engine = self._engine()
        record = engine.start_round()
        engine._fail_round(record, RuntimeError("checker journal broke"))
        with db.connect(self.db_path) as conn:
            status = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
        self.assertEqual(status, "FAILED")

    def test_concurrent_pause_and_finish_cannot_both_apply(self) -> None:
        with db.connect(self.db_path) as conn:
            db.transition_match(conn, MatchState.RUNNING)
        engine = self._engine()
        outcomes: dict[str, object] = {}

        def attempt(target: MatchState) -> None:
            try:
                outcomes[target.value] = engine.transition(target).match.status
            except ValueError as exc:
                outcomes[target.value] = exc

        for _ in range(5):
            with db.connect(self.db_path) as conn, db.transaction(conn):
                conn.execute("UPDATE matches SET status = 'RUNNING' WHERE id = 1")
            blocker = sqlite3.connect(self.db_path, isolation_level=None)
            blocker.execute("BEGIN IMMEDIATE")
            threads = [
                threading.Thread(target=attempt, args=(MatchState.FINISHED,)),
                threading.Thread(target=attempt, args=(MatchState.PAUSED,)),
            ]
            for thread in threads:
                thread.start()
            blocker.execute("COMMIT")
            blocker.close()
            for thread in threads:
                thread.join(timeout=10)

            with db.connect(self.db_path) as conn:
                final = conn.execute("SELECT status FROM matches WHERE id = 1").fetchone()[0]
            # Any serial order ends FINISHED: pause-then-finish, or finish then a
            # rejected pause. Never PAUSED after FINISHED.
            self.assertEqual(final, "FINISHED")
            self.assertEqual(outcomes["FINISHED"], MatchState.FINISHED)

    def test_transition_records_telemetry_only_when_state_changes(self) -> None:
        engine = self._engine()
        engine.transition(MatchState.RUNNING)
        engine.transition(MatchState.RUNNING)
        with db.connect(self.db_path) as conn:
            events = conn.execute(
                "SELECT payload_json FROM telemetry_events WHERE event_type = ?",
                ("match.state_changed",),
            ).fetchall()
        self.assertEqual(
            [json.loads(row[0]) for row in events], [{"from": "CREATED", "to": "RUNNING"}]
        )


class MigrationTest(TempDatabaseCase):
    def test_fresh_database_is_current_and_uses_wal(self) -> None:
        with db.connect(self.db_path) as conn:
            self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(teams)")}
        self.assertIn("active", columns)

    def test_up_to_date_database_runs_no_migrations(self) -> None:
        def must_not_run(_conn: sqlite3.Connection) -> None:
            raise AssertionError("an applied migration ran again")

        steps = tuple((version, must_not_run) for version, _ in db.MIGRATIONS)
        with db.connect(self.db_path) as conn:
            db.initialize_schema(conn, migrations=steps)

    def test_failed_migration_rolls_back_completely(self) -> None:
        def half_done(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE half_done (id INTEGER PRIMARY KEY)")
            conn.execute("ALTER TABLE matches ADD COLUMN half_done INTEGER")
            raise RuntimeError("migration failed partway")

        steps = db.MIGRATIONS + ((db.SCHEMA_VERSION + 1, half_done),)
        with db.connect(self.db_path) as conn:
            with self.assertRaises(RuntimeError):
                db.initialize_schema(conn, migrations=steps)
            self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE name = 'half_done'"
            ).fetchone()
            columns = {row[1] for row in conn.execute("PRAGMA table_info(matches)")}
        self.assertIsNone(table)
        self.assertNotIn("half_done", columns)
        self.assert_writable_now()

    def test_unversioned_database_from_before_migrations_is_upgraded(self) -> None:
        legacy = os.path.join(self.tmp, "legacy.db")
        with db.connect(legacy) as conn:
            db.initialize_schema(conn)
            conn.execute("PRAGMA user_version = 0")
            conn.execute("ALTER TABLE teams DROP COLUMN active")
            conn.execute("ALTER TABLE services DROP COLUMN active")
            conn.execute(
                "INSERT INTO teams (id, name, token, ip_address) VALUES (1, 'Team 1', 't', 'ip')"
            )
        with db.connect(legacy) as conn:
            db.initialize_schema(conn)
            self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT active FROM teams").fetchone()[0], 1)


class ReadPathTest(TempDatabaseCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync(2)
        self.previous_db = os.environ.get("GAMESERVER_DB_PATH")
        os.environ["GAMESERVER_DB_PATH"] = self.db_path
        self.observer = sqlite3.connect(self.db_path, isolation_level=None)

    def tearDown(self) -> None:
        self.observer.close()
        if self.previous_db is None:
            os.environ.pop("GAMESERVER_DB_PATH", None)
        else:
            os.environ["GAMESERVER_DB_PATH"] = self.previous_db
        super().tearDown()

    def _data_version(self) -> int:
        return int(self.observer.execute("PRAGMA data_version").fetchone()[0])

    def _call(self, method_name: str) -> list[tuple[int, dict]]:
        responses: list[tuple[int, dict]] = []
        handler = object.__new__(main.GameserverAPIHandler)
        handler._json = lambda code, body, headers=None: responses.append((code, body))
        getattr(handler, method_name)()
        return responses

    def test_score_reads_do_not_write_when_the_journal_is_complete(self) -> None:
        self.add_history(scored_team=1, attacker_team=2)
        with db.connect(self.db_path) as conn:
            self.assertFalse(score_events_missing(conn))
        before = self._data_version()
        self.assertEqual(self._call("_scores")[0][0], 200)
        self.assertEqual(self._call("_dashboard")[0][0], 200)
        self.assertEqual(self._data_version(), before)

    def test_score_reads_repair_a_lagging_journal(self) -> None:
        self.add_history(scored_team=1, attacker_team=2)
        with db.connect(self.db_path) as conn, db.transaction(conn):
            conn.execute(
                """
                INSERT INTO checker_results (match_id, team_id, service_id, round_number,
                    operation, plugin_name, plugin_version, status, message,
                    duration_ms, data_json)
                VALUES (1, 1, 1, 1, 'GET', 'example-vuln', '1', 'UP', 'ok', 1, '{}')
                """
            )
            self.assertTrue(score_events_missing(conn))
        body = self._call("_scores")[0][1]
        team1 = next(row for row in body["standings"] if row["team_id"] == 1)
        self.assertEqual(team1["defense"], 2.0)
        with db.connect(self.db_path) as conn:
            self.assertFalse(score_events_missing(conn))


class HttpRoutingTest(unittest.TestCase):
    operator_token = "sc023-operator-token-for-routing-tests"

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="sandcastle-sc023-http-")
        cls.db_path = os.path.join(cls.tmp, "gameserver.db")
        cls.previous_db = os.environ.get("GAMESERVER_DB_PATH")
        os.environ["GAMESERVER_DB_PATH"] = cls.db_path
        config = os.path.join(cls.tmp, "arena.env")
        write_config(config, 2)
        main.prepare_database(config)
        main.GameserverAPIHandler.operator_token = cls.operator_token
        main.GameserverAPIHandler.tick_engine = None
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), main.GameserverAPIHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        if cls.previous_db is None:
            os.environ.pop("GAMESERVER_DB_PATH", None)
        else:
            os.environ["GAMESERVER_DB_PATH"] = cls.previous_db
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read().decode())

    def test_every_endpoint_answers_with_and_without_the_api_prefix(self) -> None:
        for path in ("/health", "/match", "/teams", "/services", "/standings", "/dashboard"):
            with self.subTest(path=path):
                self.assertEqual(self._get(path)[0], 200)
                self.assertEqual(self._get(f"/api{path}")[0], 200)

    def test_teams_and_services_report_active_flags(self) -> None:
        _, body = self._get("/api/teams")
        self.assertEqual([team["active"] for team in body["teams"]], [True, True])
        self.assertNotIn("token", body["teams"][0])

    def test_errors_share_one_shape(self) -> None:
        status, body = self._get("/api/does-not-exist")
        self.assertEqual((status, body), (404, {"code": "NOT_FOUND", "error": "not found"}))
        status, body = self._get("/api/rounds/current")
        self.assertEqual(status, 404)
        self.assertEqual(set(body), {"code", "error"})

    def test_unexpected_errors_do_not_leak_internals(self) -> None:
        with mock.patch.object(
            main.GameserverAPIHandler,
            "_get_teams",
            side_effect=sqlite3.OperationalError("no such table: secret_internal_table"),
        ):
            status, body = self._get("/teams")
        self.assertEqual(status, 500)
        self.assertEqual(body, {"code": "INTERNAL_ERROR", "error": "internal server error"})


class CheckerProviderCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sandcastle-sc023-checker-")
        service_dir = Path(self.tmp) / "example-vuln"
        service_dir.mkdir()
        self.checker_path = service_dir / "checker.py"
        shutil.copy(ROOT / "services" / "example-vuln" / "checker.py", self.checker_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plugin_is_loaded_once_and_reloaded_when_the_file_changes(self) -> None:
        provider = FilesystemCheckerProvider(self.tmp)
        first = provider("example-vuln")
        self.assertIs(provider("example-vuln"), first)

        with open(self.checker_path, "a", encoding="utf-8") as handle:
            handle.write("\n# replaced by a generated challenge\n")
        stat = self.checker_path.stat()
        os.utime(self.checker_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

        self.assertIsNot(provider("example-vuln"), first)


class RoundRecordTest(unittest.TestCase):
    def test_round_record_round_trips_through_a_row(self) -> None:
        row = (7, 1, 3, "RUNNING", "s", "d", None, 120, None)
        record = RoundRecord.from_row(row)
        self.assertIs(record.status, RoundState.RUNNING)
        self.assertEqual(
            tuple(record.as_dict().values()),
            (7, 1, 3, "RUNNING", "s", "d", None, 120, None),
        )


if __name__ == "__main__":
    unittest.main()
