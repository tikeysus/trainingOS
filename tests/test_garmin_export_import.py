from __future__ import annotations

import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from trainingos.config import DATABASE_PATH_ENV
from trainingos.ingestion import FitMessage
from trainingos.ingestion.garmin_export_import import main
from trainingos.storage import connect_database


class GarminExportImportCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.archive = self.root / "garmin-export.zip"
        self.preview_db = self.root / "preview" / "garmin.sqlite3"
        self.preview_raw = self.root / "preview" / "raw"
        self.production_db = self.root / "production.sqlite3"
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("activity.fit", b"sanitized activity fit")
            archive.writestr(
                "DI_CONNECT/DI-Connect-Wellness/wellnessSleepData_2026-06-15.json",
                json.dumps([{
                    "dailySleepDTO": {
                        "calendarDate": "2026-06-15",
                        "sleepTimeSeconds": 25380,
                        "averageHRV": 52,
                    }
                }]),
            )
            archive.writestr(
                "DI_CONNECT/DI-Connect-Wellness/wellnessEpochSummaries_2026-06-15.json",
                json.dumps([{
                    "calendarDate": "2026-06-15",
                    "restingHeartRate": 48,
                    "averageStressLevel": 32,
                }]),
            )
            archive.writestr(
                "DI_CONNECT/DI-Connect-User/user_profile.json",
                '{"name":"must not be retained"}',
            )
            archive.writestr("unrecognized/summary.csv", "ignored,data")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_imports_activity_and_wellness_to_same_isolated_database(self) -> None:
        output = StringIO()
        with patch.dict(
            os.environ,
            {DATABASE_PATH_ENV: str(self.production_db)},
            clear=True,
        ), patch(
            "trainingos.ingestion.fit.read_fit_messages",
            return_value=self._activity_messages(),
        ), redirect_stdout(output), patch(
            "trainingos.ingestion.garmin_export_import.refresh_training_data",
        ) as refresh:
            result = main([
                str(self.archive),
                "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
                "--timezone", "America/Toronto",
            ])

        self.assertEqual(0, result)
        self.assertIn("activities=1", output.getvalue())
        self.assertIn("health_dates=2026-06-15..2026-06-15", output.getvalue())
        refresh.assert_called_once()
        self.assertEqual("America/Toronto", refresh.call_args.kwargs["timezone"])
        self.assertNotEqual(self.production_db, self.preview_db)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])
            self.assertEqual(
                2,
                connection.execute(
                    "SELECT COUNT(*) FROM metric_values WHERE metric_key IN ('sleep_duration', 'resting_heart_rate')"
                ).fetchone()[0],
            )
            sources = {
                row[0]
                for row in connection.execute("SELECT DISTINCT source FROM raw_source_records")
            }
            self.assertEqual({"manual_fit", "garmin_json"}, sources)
            raw_paths = [
                Path(row[0])
                for row in connection.execute(
                    "SELECT storage_path FROM raw_source_records WHERE storage_path IS NOT NULL"
                )
            ]
            self.assertTrue(raw_paths)
            self.assertTrue(all(path.is_relative_to(self.preview_raw.resolve()) for path in raw_paths))
            self.assertFalse(connection.execute(
                "SELECT 1 FROM raw_source_records WHERE external_id LIKE '%must not be retained%'"
            ).fetchone())

    def test_second_import_is_idempotent_and_refreshes_after_completion(self) -> None:
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._activity_messages()):
            first = main([
                str(self.archive), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])
            second = main([
                str(self.archive), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])

        self.assertEqual(0, first)
        self.assertEqual(0, second)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])
            self.assertEqual(4, connection.execute(
                "SELECT COUNT(*) FROM sync_runs WHERE status='completed'"
            ).fetchone()[0])

    def test_wellness_only_archive_imports_without_fit_files(self) -> None:
        wellness = self.root / "wellness-only.zip"
        with zipfile.ZipFile(wellness, "w") as archive:
            archive.writestr(
                "wellnessSleepData_2026-06-15.json",
                json.dumps([{"dailySleepDTO": {"calendarDate": "2026-06-15", "sleepTimeSeconds": 20000}}]),
            )
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            result = main([
                str(wellness), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])
        self.assertEqual(0, result)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])

    def test_fit_only_archive_imports_without_wellness_files(self) -> None:
        fit_only = self.root / "fit-only.zip"
        with zipfile.ZipFile(fit_only, "w") as archive:
            archive.writestr("activity.fit", b"sanitized fit")
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._activity_messages()):
            result = main([
                str(fit_only), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])
        self.assertEqual(0, result)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])

    def test_plain_fit_file_imports_without_being_opened_as_a_wellness_zip(self) -> None:
        fit_path = self.root / "single-activity.fit"
        fit_path.write_bytes(b"sanitized fit")
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._activity_messages()):
            result = main([
                str(fit_path), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])
        self.assertEqual(0, result)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])

    def test_refuses_configured_production_database_as_preview_target(self) -> None:
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                main([str(self.archive), "--database", str(self.production_db)])
        self.assertNotEqual(0, raised.exception.code)
        self.assertFalse(self.production_db.exists())

    def test_refuses_configured_production_raw_directory(self) -> None:
        production_raw = self.root / "production-raw"
        with patch.dict(
            os.environ,
            {
                DATABASE_PATH_ENV: str(self.production_db),
                "TRAININGOS_RAW_DATA_DIR": str(production_raw),
            },
            clear=True,
        ):
            with self.assertRaises(SystemExit) as raised:
                main([
                    str(self.archive), "--database", str(self.preview_db),
                    "--raw-data-dir", str(production_raw),
                ])
        self.assertNotEqual(0, raised.exception.code)
        self.assertFalse(production_raw.exists())

    def test_refuses_database_and_raw_directory_path_collision(self) -> None:
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                main([
                    str(self.archive), "--database", str(self.preview_db),
                    "--raw-data-dir", str(self.preview_db),
                ])
        self.assertNotEqual(0, raised.exception.code)
        self.assertFalse(self.preview_db.exists())

    def test_import_does_not_require_anthropic_api_key(self) -> None:
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._activity_messages()):
            result = main([
                str(self.archive), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])
        self.assertEqual(0, result)

    def test_malformed_archive_fails_without_creating_database(self) -> None:
        malformed = self.root / "bad.zip"
        malformed.write_bytes(b"not a zip")
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                main([str(malformed), "--database", str(self.preview_db)])
        self.assertNotEqual(0, raised.exception.code)
        self.assertFalse(self.preview_db.exists())

    def test_archive_with_no_supported_records_fails_and_does_not_refresh(self) -> None:
        empty = self.root / "unsupported.zip"
        with zipfile.ZipFile(empty, "w") as archive:
            archive.writestr("metadata.csv", "ignored")
            archive.writestr("customer_data/customer.json", '{"private":true}')
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.garmin_export_import.refresh_training_data") as refresh:
            with self.assertRaises(SystemExit) as raised:
                main([
                    str(empty), "--database", str(self.preview_db),
                    "--raw-data-dir", str(self.preview_raw),
                ])
        self.assertNotEqual(0, raised.exception.code)
        refresh.assert_not_called()
        self.assertFalse(self.preview_db.exists())

    def test_invalid_json_import_fails_without_refresh(self) -> None:
        bad = self.root / "bad-json.zip"
        with zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("wellnessSleepData_2026-06-15.json", b"{")
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.garmin_export_import.refresh_training_data") as refresh:
            with self.assertRaises(SystemExit) as raised:
                main([
                    str(bad), "--database", str(self.preview_db),
                    "--raw-data-dir", str(self.preview_raw),
                ])
        self.assertNotEqual(0, raised.exception.code)
        refresh.assert_not_called()

    def test_partial_source_failure_can_be_retried_without_duplicating_activities(self) -> None:
        partial = self.root / "partial-export.zip"
        with zipfile.ZipFile(partial, "w") as archive:
            archive.writestr("activity.fit", b"sanitized activity fit")
            archive.writestr("wellnessSleepData_2026-06-15.json", b"{")
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True), \
             patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._activity_messages()):
            with patch("trainingos.ingestion.garmin_export_import.refresh_training_data") as refresh:
                with self.assertRaises(SystemExit):
                    main([
                        str(partial), "--database", str(self.preview_db),
                        "--raw-data-dir", str(self.preview_raw),
                    ])
                refresh.assert_not_called()
            with connect_database(self.preview_db) as connection:
                self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
                self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM weekly_summaries").fetchone()[0])
            with zipfile.ZipFile(partial, "w") as archive:
                archive.writestr("activity.fit", b"sanitized activity fit")
                archive.writestr(
                    "wellnessSleepData_2026-06-15.json",
                    json.dumps([{"dailySleepDTO": {"calendarDate": "2026-06-15", "sleepTimeSeconds": 20000}}]),
                )
            result = main([
                str(partial), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ])

        self.assertEqual(0, result)
        with connect_database(self.preview_db) as connection:
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM weekly_summaries").fetchone()[0])

    def test_default_import_timezone_is_toronto_and_environment_can_override(self) -> None:
        health_zip = self.root / "health.zip"
        with zipfile.ZipFile(health_zip, "w") as archive:
            archive.writestr(
                "wellnessSleepData_2026-06-15.json",
                json.dumps([{"dailySleepDTO": {"calendarDate": "2026-06-15", "sleepTimeSeconds": 20000}}]),
            )
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            self.assertEqual(0, main([
                str(health_zip), "--database", str(self.preview_db),
                "--raw-data-dir", str(self.preview_raw),
            ]))
        with connect_database(self.preview_db) as connection:
            timezone = connection.execute("SELECT timezone FROM records LIMIT 1").fetchone()[0]
        self.assertEqual("America/Toronto", timezone)

    def test_invalid_timezone_is_rejected_before_database_creation(self) -> None:
        with patch.dict(os.environ, {DATABASE_PATH_ENV: str(self.production_db)}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                main([
                    str(self.archive), "--database", str(self.preview_db),
                    "--timezone", "Not/A_Timezone",
                ])
        self.assertNotEqual(0, raised.exception.code)
        self.assertFalse(self.preview_db.exists())

    @staticmethod
    def _activity_messages() -> tuple[FitMessage, ...]:
        start = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
        return (
            FitMessage("file_id", {"type": "activity", "serial_number": 123, "time_created": start}),
            FitMessage("session", {
                "sport": "running", "start_time": start, "timestamp": start,
                "total_timer_time": 3600.0, "total_elapsed_time": 3600.0,
                "total_distance": 10000.0,
            }),
            FitMessage("record", {
                "timestamp": start, "heart_rate": 140,
                "position_lat": 43.65, "position_long": -79.38,
            }),
        )


if __name__ == "__main__":
    unittest.main()
