from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from trainingos.presentation.dashboard import dashboard_payload
from trainingos.coach_web import create_server
from trainingos.providers import FakeChatProvider, OpenRouterHealth
from trainingos.storage import apply_migrations, connect_database


class DashboardPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "dashboard.sqlite3"
        self.connection = connect_database(self.database_path)
        apply_migrations(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.temporary_directory.cleanup()

    def test_empty_database_has_explicit_empty_states_and_reserved_plan_area(self) -> None:
        payload = dashboard_payload(self.connection)

        self.assertEqual("empty", payload["status"])
        self.assertEqual([], payload["weeks"])
        self.assertEqual([], payload["recovery"]["sleep_duration"])
        self.assertEqual([], payload["recovery"]["hrv_overnight"])
        self.assertEqual([], payload["recovery"]["resting_heart_rate"])
        self.assertFalse(payload["plan"]["available"])
        self.assertIsNone(payload["block"])
        self.assertNotIn("readiness", payload)
        self.assertNotIn("health_score", payload)

    def test_payload_returns_latest_weekly_metrics_in_chronological_order(self) -> None:
        self._insert_metric("distance-1", "weekly_distance", 42000, "m", "2026-06-01")
        self._insert_metric("distance-2", "weekly_distance", 57000, "m", "2026-06-08")
        self._insert_metric("long-2", "weekly_long_run", 24000, "m", "2026-06-08")
        self._insert_metric("pace-2", "marathon_pace_volume", 8000, "m", "2026-06-08")

        payload = dashboard_payload(self.connection, weeks=1)

        self.assertEqual("ready", payload["status"])
        self.assertEqual(1, len(payload["weeks"]))
        week = payload["weeks"][0]
        self.assertEqual("2026-06-08", week["week_start"])
        self.assertEqual({"value": 57000.0, "unit": "m"}, week["distance"])
        self.assertEqual({"value": 24000.0, "unit": "m"}, week["long_run"])
        self.assertEqual({"value": 8000.0, "unit": "m"}, week["marathon_pace_volume"])

    def test_recovery_series_keep_units_dates_and_missing_days_as_gaps(self) -> None:
        self._insert_health("health-1", "2026-06-14", "sleep_duration", 25200, "s")
        self._insert_health("health-1", "2026-06-14", "hrv_overnight", 52, "ms")
        self._insert_health("health-2", "2026-06-16", "resting_heart_rate", 48, "bpm")

        payload = dashboard_payload(self.connection)

        self.assertEqual(
            [{"date": "2026-06-14", "value": 25200.0, "unit": "s"}],
            payload["recovery"]["sleep_duration"],
        )
        self.assertEqual(
            [{"date": "2026-06-14", "value": 52.0, "unit": "ms"}],
            payload["recovery"]["hrv_overnight"],
        )
        self.assertEqual(
            [{"date": "2026-06-16", "value": 48.0, "unit": "bpm"}],
            payload["recovery"]["resting_heart_rate"],
        )

    def test_dashboard_exposes_current_training_block_but_no_unmodeled_workouts(self) -> None:
        self.connection.execute(
            """
            INSERT INTO records (record_id, record_type, timezone, created_at, updated_at,
                                 provenance_kind)
            VALUES ('block-1', 'training_block', 'America/Toronto',
                    '2026-06-01T00:00:00+00:00', '2026-06-01T00:00:00+00:00', 'user_entered')
            """
        )
        self.connection.execute(
            "INSERT INTO training_blocks (record_id, goal, start_date, race_date) VALUES (?, ?, ?, ?)",
            ("block-1", "Summer base", "2026-06-01", "2026-08-31"),
        )

        payload = dashboard_payload(self.connection)

        self.assertEqual({
            "goal": "Summer base", "start_date": "2026-06-01", "race_date": "2026-08-31", "ended_at": None,
        }, payload["block"])
        self.assertFalse(payload["plan"]["available"])

    def _insert_metric(
        self, record_id: str, key: str, value: float, unit: str, date: str
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO records (record_id, record_type, timezone, created_at, updated_at,
                                 provenance_kind, method_name, method_version)
            VALUES (?, 'metric_evidence', 'America/Toronto', ?, ?, 'computed', 'fixture', '1.0.0')
            """,
            (record_id, f"{date}T12:00:00+00:00", f"{date}T12:00:00+00:00"),
        )
        self.connection.execute(
            """
            INSERT INTO metric_evidence (record_id, metric_key, metric_value, unit,
                                         window_start, window_end)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (record_id, key, value, unit, f"{date}T00:00:00+00:00", f"{date}T23:59:59+00:00"),
        )
        self.connection.commit()

    def _insert_health(
        self, record_id: str, date: str, key: str, value: float, unit: str
    ) -> None:
        row = self.connection.execute(
            "SELECT 1 FROM daily_health WHERE record_id = ?", (record_id,)
        ).fetchone()
        if row is None:
            self.connection.execute(
                """
                INSERT INTO records (record_id, record_type, timezone, created_at, updated_at,
                                     provenance_kind)
                VALUES (?, 'daily_health', 'America/Toronto', ?, ?, 'imported')
                """,
                (record_id, f"{date}T12:00:00+00:00", f"{date}T12:00:00+00:00"),
            )
            self.connection.execute(
                "INSERT INTO daily_health (record_id, local_date) VALUES (?, ?)",
                (record_id, date),
            )
        self.connection.execute(
            """
            INSERT INTO metric_values (owner_record_id, metric_key, metric_status,
                                       metric_value, unit)
            VALUES (?, ?, 'measured', ?, ?)
            """,
            (record_id, key, value, unit),
        )
        self.connection.commit()


class DashboardWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "dashboard.sqlite3"
        with connect_database(self.database_path) as connection:
            apply_migrations(connection)
        self.server = create_server(
            host="127.0.0.1", port=0, database_path=self.database_path,
            provider=FakeChatProvider("Local coach answer."),
            provider_health=lambda: OpenRouterHealth(
                chat_model="google/gemini-3.1-flash-lite", available=False, error="offline"
            ),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.temporary_directory.cleanup()

    def test_homepage_is_block_first_and_chart_interactions_are_present(self) -> None:
        with urllib.request.urlopen(self.base_url) as response:
            body = response.read().decode()
        self.assertEqual(200, response.status)
        self.assertIn("Training block", body)
        self.assertIn("Recovery", body)
        self.assertIn("No training plan imported yet", body)
        self.assertIn("pointermove", body)
        self.assertIn("pointerdown", body)
        self.assertIn("wheel", body)
        self.assertIn("Shift+wheel", body)
        self.assertIn("/api/dashboard", body)
        self.assertIn("/api/coach", body)

    def test_dashboard_api_returns_empty_state_and_validates_week_range(self) -> None:
        with urllib.request.urlopen(self.base_url + "/api/dashboard") as response:
            payload = json.loads(response.read())
        self.assertEqual("empty", payload["status"])
        self.assertFalse(payload["plan"]["available"])
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(self.base_url + "/api/dashboard?weeks=0")
        self.assertEqual(400, raised.exception.code)

    def test_coach_route_redirects_to_dashboard(self) -> None:
        with urllib.request.urlopen(self.base_url + "/coach") as response:
            body = response.read().decode()
        self.assertEqual(200, response.status)
        self.assertTrue(response.geturl().endswith("/#coach"))
        self.assertIn("Your work, in context.", body)


if __name__ == "__main__":
    unittest.main()
