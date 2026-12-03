"""Tests for Garmin activity sync orchestration."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from trainingos.ingestion import (
    GarminActivityAdapter,
    GarminActivityPage,
    GarminActivitySummary,
    SyncDisposition,
    SyncError,
    SyncOptions,
    SyncRecord,
    SyncReport,
    SyncRunner,
    SyncStatus,
)
from trainingos.ingestion.garmin import (
	GARMIN_API_KEY_ENV,
    GarminConnectClient,
)
from trainingos.ingestion.daily_sync import main as daily_sync_main
from trainingos.storage import apply_migrations, connect_database

# ---------------------------------------------------------------------------
# Shared fixtures — no real Garmin credentials
# ---------------------------------------------------------------------------

_FAKE_API_KEY = "personal-api-key-fixture"
_FAKE_CREDS = {GARMIN_API_KEY_ENV: _FAKE_API_KEY}


def _stub_report(
    *,
    status: SyncStatus = SyncStatus.COMPLETED,
    imported_count: int = 0,
    cursor_end: str | None = None,
) -> SyncReport:
    return SyncReport(
        sync_run_id="stub-run-id",
        source="garmin",
        status=status,
        cursor_start=None,
        cursor_end=cursor_end,
        imported_count=imported_count,
        skipped_count=0,
        failed_count=0,
        dry_run=False,
    )


# ===========================================================================
# F (state) + pipeline: GarminActivityAdapter + SyncRunner with stub handler
# These test cursor logic, idempotency, and run transitions without main().
# ===========================================================================


class _StubGarminClient:
    """Controllable GarminClient for adapter + runner integration tests."""

    def __init__(self, pages: list[GarminActivityPage]) -> None:
        self._pages = list(pages)
        self.cursors_received: list[str | None] = []

    def fetch_activity_summaries(
        self, cursor: str | None, limit: int
    ) -> GarminActivityPage:
        self.cursors_received.append(cursor)
        if self._pages:
            return self._pages.pop(0)
        return GarminActivityPage(activities=(), done=True)


def _activity_summary(
    activity_id: str,
    updated_at: datetime,
    payload: dict,
) -> GarminActivitySummary:
    return GarminActivitySummary(
        external_id=activity_id,
        updated_at=updated_at,
        payload=payload,
    )


class GarminAdapterSyncTests(unittest.TestCase):
    """GarminActivityAdapter + SyncRunner with a stub handler."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self._tmpdir.name) / "training.sqlite3"
        self._connection = connect_database(db_path)
        apply_migrations(self._connection)
        self._connection.execute(
            """
            CREATE TABLE garmin_stub_imports (
                external_id TEXT PRIMARY KEY
            )
            """
        )
        self._connection.commit()

        self._runner = SyncRunner(
            self._connection,
            clock=lambda: datetime(2026, 6, 20, 12, 0, tzinfo=UTC),
            sleeper=lambda _: None,
        )

    def tearDown(self) -> None:
        self._connection.close()
        self._tmpdir.cleanup()

    def _idempotent_handler(
        self,
        connection: sqlite3.Connection,
        record: SyncRecord[GarminActivitySummary],
    ) -> SyncDisposition:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO garmin_stub_imports (external_id) VALUES (?)",
            (record.external_id,),
        )
        return SyncDisposition.IMPORTED if cursor.rowcount else SyncDisposition.SKIPPED

    def _summary_page(
        self, activities: list[tuple[str, datetime]], done: bool = True
    ) -> GarminActivityPage:
        return GarminActivityPage(
            activities=tuple(
                _activity_summary(aid, ts, {"activityId": int(aid)})
                for aid, ts in activities
            ),
            done=done,
        )

    # F. State-Based

    def test_sync_run_transitions_to_completed_on_clean_sync(self) -> None:
        page = self._summary_page([("12345678901", datetime(2026, 6, 16, 12, 0, tzinfo=UTC))])
        client = _StubGarminClient([page])
        adapter = GarminActivityAdapter(client)

        report = self._runner.run(adapter, self._idempotent_handler)

        self.assertEqual(SyncStatus.COMPLETED, report.status)
        self.assertEqual(1, report.imported_count)

    def test_sync_run_transitions_to_failed_on_nonretryable_error(self) -> None:
        class FailingClient:
            def fetch_activity_summaries(self, cursor, limit):
                raise SyncError("auth_failed", "invalid session", retryable=False)

        adapter = GarminActivityAdapter(FailingClient())
        report = self._runner.run(adapter, self._idempotent_handler)

        self.assertEqual(SyncStatus.FAILED, report.status)

    def test_cursor_advances_to_last_imported_activity(self) -> None:
        page = self._summary_page(
            [
                ("12345678901", datetime(2026, 6, 16, 12, 0, tzinfo=UTC)),
                ("12345678902", datetime(2026, 6, 17, 20, 0, tzinfo=UTC)),
            ]
        )
        client = _StubGarminClient([page])
        adapter = GarminActivityAdapter(client)

        self._runner.run(adapter, self._idempotent_handler)

        row = self._connection.execute(
            "SELECT cursor FROM sync_checkpoints WHERE source = 'garmin'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("12345678902", row["cursor"])

    def test_idempotent_double_run_skips_already_imported_activities(self) -> None:
        page = self._summary_page([("12345678901", datetime(2026, 6, 16, 12, 0, tzinfo=UTC))])
        client = _StubGarminClient([page])
        adapter = GarminActivityAdapter(client)
        first = self._runner.run(adapter, self._idempotent_handler)

        overlap_page = GarminActivityPage(
            activities=(
                _activity_summary(
                    "12345678901",
                    datetime(2026, 6, 16, 12, 0, tzinfo=UTC),
                    {"activityId": 12345678901},
                ),
            ),
            done=True,
        )
        client2 = _StubGarminClient([overlap_page])
        adapter2 = GarminActivityAdapter(client2)
        second = self._runner.run(adapter2, self._idempotent_handler)

        self.assertEqual(SyncStatus.COMPLETED, first.status)
        self.assertEqual(SyncStatus.COMPLETED, second.status)
        self.assertEqual(1, first.imported_count)
        # Re-processed from overlapping window — skipped because already present.
        self.assertEqual(0, second.imported_count)
        self.assertEqual(
            1,
            self._connection.execute(
                "SELECT COUNT(*) FROM garmin_stub_imports"
            ).fetchone()[0],
        )

    def test_second_run_receives_cursor_from_first_run(self) -> None:
        page1 = self._summary_page([("12345678901", datetime(2026, 6, 16, 12, 0, tzinfo=UTC))])
        client = _StubGarminClient([page1])
        adapter = GarminActivityAdapter(client)
        self._runner.run(adapter, self._idempotent_handler)

        client2 = _StubGarminClient([GarminActivityPage(activities=(), done=True)])
        adapter2 = GarminActivityAdapter(client2)
        self._runner.run(adapter2, self._idempotent_handler)

        self.assertIsNone(client.cursors_received[0])
        self.assertIsNotNone(client2.cursors_received[0])
        self.assertIn("12345678901", client2.cursors_received[0])


# ===========================================================================
# daily_sync.main() — pipeline orchestration (SyncRunner and refresh mocked)
# ===========================================================================


class DailySyncOrchestrationTests(unittest.TestCase):
    """daily_sync.main() wires migrations → sync → refresh."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._root = Path(self._tmpdir.name)
        self._database_path = self._root / "training.sqlite3"

        conn = connect_database(self._database_path)
        apply_migrations(conn)
        conn.close()

        self._env = {
            **_FAKE_CREDS,
            "TRAININGOS_DB_PATH": str(self._database_path),
            "TRAININGOS_LOCAL_TIMEZONE": "UTC",
        }

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _fake_client_cls(self) -> MagicMock:
        """Mock GarminConnectClient class; instance returns empty done page."""
        instance = MagicMock()
        instance.fetch_activity_summaries.return_value = GarminActivityPage(
            activities=(), done=True
        )
        return MagicMock(return_value=instance)

    def _run(
        self,
        *,
        runner_return: SyncReport | None = None,
    ) -> tuple[int, MagicMock, MagicMock]:
        report = runner_return or _stub_report()
        mock_runner_cls = MagicMock()
        mock_runner_cls.return_value.run.return_value = report
        mock_refresh = MagicMock()

        with (
            patch.dict("os.environ", self._env, clear=False),
            patch("trainingos.ingestion.daily_sync.GarminConnectClient", self._fake_client_cls()),
            patch("trainingos.ingestion.daily_sync.SyncRunner", mock_runner_cls),
            patch("trainingos.ingestion.daily_sync.refresh_training_data", mock_refresh),
        ):
            exit_code = daily_sync_main()

        return exit_code, mock_runner_cls, mock_refresh

    # A. Happy Path

    def test_full_pipeline_exits_zero_on_success(self) -> None:
        exit_code, _, _ = self._run()
        self.assertEqual(0, exit_code)

    def test_refresh_called_after_sync(self) -> None:
        call_order: list[str] = []

        mock_runner_cls = MagicMock()
        mock_runner_cls.return_value.run.side_effect = lambda *a, **kw: (
            call_order.append("sync") or _stub_report()
        )
        mock_refresh = MagicMock(side_effect=lambda *a, **kw: call_order.append("refresh"))

        with (
            patch.dict("os.environ", self._env, clear=False),
            patch("trainingos.ingestion.daily_sync.GarminConnectClient", self._fake_client_cls()),
            patch("trainingos.ingestion.daily_sync.SyncRunner", mock_runner_cls),
            patch("trainingos.ingestion.daily_sync.refresh_training_data", mock_refresh),
        ):
            daily_sync_main()

        self.assertEqual(["sync", "refresh"], call_order)

    def test_sync_run_row_recorded_as_completed(self) -> None:
        self._run()

        conn = connect_database(self._database_path)
        row = conn.execute(
            "SELECT status FROM sync_runs WHERE source = 'garmin'"
        ).fetchone()
        conn.close()
        self.assertEqual("completed", row["status"])

    # B. Boundary Values

    def test_zero_new_activities_exits_zero(self) -> None:
        exit_code, _, refresh = self._run(runner_return=_stub_report(imported_count=0))
        self.assertEqual(0, exit_code)
        refresh.assert_called_once()

    # C. Equivalence Partitioning

    def test_sync_failure_exits_one(self) -> None:
        failed = _stub_report(status=SyncStatus.FAILED)
        exit_code, _, _ = self._run(runner_return=failed)
        self.assertEqual(1, exit_code)

    def test_refresh_failure_exits_one(self) -> None:
        mock_runner_cls = MagicMock()
        mock_runner_cls.return_value.run.return_value = _stub_report()

        with (
            patch.dict("os.environ", self._env, clear=False),
            patch("trainingos.ingestion.daily_sync.GarminConnectClient", self._fake_client_cls()),
            patch("trainingos.ingestion.daily_sync.SyncRunner", mock_runner_cls),
            patch(
                "trainingos.ingestion.daily_sync.refresh_training_data",
                side_effect=RuntimeError("refresh exploded"),
            ),
        ):
            exit_code = daily_sync_main()

        self.assertEqual(1, exit_code)

    # D. Credential safety — no email/password in sync_errors table

    def test_credentials_absent_from_sync_errors_table(self) -> None:
        garmin_instance = MagicMock()
        garmin_instance.fetch_activity_summaries.side_effect = Exception(
            f"request failed for {_FAKE_API_KEY}"
        )
        fake_client_cls = MagicMock(return_value=garmin_instance)

        with (
            patch.dict("os.environ", self._env, clear=False),
            patch("trainingos.ingestion.daily_sync.GarminConnectClient", fake_client_cls),
            patch("trainingos.ingestion.daily_sync.refresh_training_data"),
        ):
            daily_sync_main()

        conn = connect_database(self._database_path)
        rows = conn.execute("SELECT message FROM sync_errors").fetchall()
        conn.close()
        all_messages = " ".join(row["message"] for row in rows)
        self.assertNotIn(_FAKE_API_KEY, all_messages)

    # E. State — migrations applied before sync

    def test_migrations_applied_before_sync_runner_is_created(self) -> None:
        """SyncRunner construction implies the schema is already present."""
        construction_order: list[str] = []

        original_apply = __import__("trainingos.storage", fromlist=["apply_migrations"]).apply_migrations

        def tracking_migrations(conn):
            construction_order.append("migrations")
            return original_apply(conn)

        mock_runner_cls = MagicMock()

        def tracking_runner(*args, **kwargs):
            construction_order.append("runner")
            return mock_runner_cls(*args, **kwargs)

        mock_runner_cls.return_value.run.return_value = _stub_report()

        with (
            patch.dict("os.environ", self._env, clear=False),
            patch("trainingos.ingestion.daily_sync.GarminConnectClient", self._fake_client_cls()),
            patch("trainingos.ingestion.daily_sync.apply_migrations", tracking_migrations),
            patch("trainingos.ingestion.daily_sync.SyncRunner", tracking_runner),
            patch("trainingos.ingestion.daily_sync.refresh_training_data"),
        ):
            daily_sync_main()

        self.assertEqual("migrations", construction_order[0])
        self.assertEqual("runner", construction_order[1])


if __name__ == "__main__":
    unittest.main()
