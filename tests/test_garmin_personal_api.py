from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from trainingos.ingestion import (
	FitMessage,
	GarminActivityAdapter,
	GarminActivityPage,
	GarminActivitySummary,
	GarminConnectClient,
	RawArtifactStore,
	SyncError,
	SyncRunner,
	SyncStatus,
)
from trainingos.ingestion.daily_sync import GarminActivityHandler
from trainingos.ingestion import garmin as garmin_module
from trainingos.ingestion.garmin import GARMIN_API_KEY_ENV, GARMIN_KEYCHAIN_SERVICE
from trainingos.storage import apply_migrations, connect_database


_API_KEY = "personal-api-key-fixture"
_TOKEN = "access-token-fixture"
_ACTIVITY = {
	"activityId": 1001,
	"activityName": "Sanitized Run",
	"startTimeGMT": "2026-12-01 12:00:00",
	"startTimeLocal": "2026-12-01 07:00:00",
	"activityType": {"typeKey": "running"},
}


def _fit_zip(content: bytes = b"sanitized-fit-content") -> bytes:
	buffer = BytesIO()
	with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
		archive.writestr("activity.fit", content)
	return buffer.getvalue()


class _Response(BytesIO):
	pass


class GarminPersonalApiClientTests(unittest.TestCase):
	def _client(self, responses: list[bytes | Exception], api_key: str = _API_KEY):
		calls = []

		def opener(request, timeout):
			calls.append((request, timeout))
			response = responses.pop(0)
			if isinstance(response, Exception):
				raise response
			return _Response(response)

		return GarminConnectClient(api_key=api_key, opener=opener), calls

	def test_requires_nonempty_personal_api_key_without_network_call(self) -> None:
		calls = []
		with (
			patch("trainingos.ingestion.garmin.sys.platform", "linux"),
			self.assertRaises(ValueError),
		):
			GarminConnectClient(api_key=" ", opener=lambda *args, **kwargs: calls.append(args))
		self.assertEqual([], calls)

	def test_rejected_api_key_has_sanitized_nonretryable_error(self) -> None:
		error = HTTPError("url", 401, "unauthorized", {}, BytesIO(b"private key detail"))
		client, _ = self._client([error])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertEqual("auth_failed", raised.exception.code)
		self.assertFalse(raised.exception.retryable)
		self.assertNotIn(_API_KEY, str(raised.exception))
		self.assertNotIn("private key detail", str(raised.exception))

	def test_reads_personal_api_key_from_macos_keychain_when_env_is_unset(self) -> None:
		completed = type("Result", (), {"stdout": _API_KEY, "returncode": 0})()
		with (
			patch("trainingos.ingestion.garmin.sys.platform", "darwin"),
			patch.dict("os.environ", {}, clear=True),
			patch("trainingos.ingestion.garmin.subprocess.run", return_value=completed) as run,
		):
			client = GarminConnectClient(opener=lambda *args, **kwargs: self.fail("network called"))

		self.assertEqual(_API_KEY, client._api_key)
		self.assertEqual(
			["security", "find-generic-password", "-s", GARMIN_KEYCHAIN_SERVICE, "-w"],
			run.call_args.args[0],
		)

	def test_environment_api_key_takes_precedence_over_keychain(self) -> None:
		with (
			patch.dict("os.environ", {GARMIN_API_KEY_ENV: _API_KEY}),
			patch("trainingos.ingestion.garmin.subprocess.run") as run,
		):
			client = GarminConnectClient(opener=lambda *args, **kwargs: self.fail("network called"))

		self.assertEqual(_API_KEY, client._api_key)
		run.assert_not_called()

	def test_keychain_failure_does_not_expose_keychain_error_details(self) -> None:
		completed = type("Result", (), {"stdout": "", "returncode": 1, "stderr": _API_KEY})()
		with (
			patch("trainingos.ingestion.garmin.sys.platform", "darwin"),
			patch.dict("os.environ", {}, clear=True),
			patch("trainingos.ingestion.garmin.subprocess.run", return_value=completed),
		):
			with self.assertRaises(ValueError) as raised:
				GarminConnectClient(opener=lambda *args, **kwargs: self.fail("network called"))

		self.assertNotIn(_API_KEY, str(raised.exception))

	def test_exchanges_api_key_and_uses_bearer_token_for_activity_and_fit_requests(self) -> None:
		responses = [
			_TOKEN.encode(),
			json.dumps([_ACTIVITY]).encode(),
			_fit_zip(),
		]
		client, calls = self._client(responses)

		page = client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertTrue(page.done)
		self.assertEqual(1, len(page.activities))
		self.assertEqual(b"sanitized-fit-content", page.activities[0].fit_content)
		token_request, activity_request, fit_request = [call[0] for call in calls]
		self.assertEqual("POST", token_request.method)
		self.assertEqual(f"ApiKey {_API_KEY}", token_request.get_header("Authorization"))
		self.assertEqual(f"Bearer {_TOKEN}", activity_request.get_header("Authorization"))
		self.assertEqual(f"Bearer {_TOKEN}", fit_request.get_header("Authorization"))
		self.assertIn("/download-service/files/activity/1001", fit_request.full_url)

	def test_activity_query_sorts_ascending_and_requests_cursor_overlap(self) -> None:
		responses = [
			_TOKEN.encode(),
			json.dumps([_ACTIVITY]).encode(),
			_fit_zip(),
		]
		client, calls = self._client(responses)
		cursor = "2026-12-01T11:00:00+00:00|900"

		client.fetch_activity_summaries(cursor=cursor, limit=20)

		query = parse_qs(urlparse(calls[1][0].full_url).query)
		self.assertEqual(["asc"], query["sortOrder"])
		self.assertEqual(["20"], query["limit"])
		self.assertEqual(["0"], query["start"])
		self.assertLessEqual(query["startDate"][0], "2026-12-01")

	def test_pagination_advances_offset_and_preserves_ascending_cursor_order(self) -> None:
		second = {**_ACTIVITY, "activityId": 1002, "startTimeGMT": "2026-12-02 12:00:00"}
		responses = [
			_TOKEN.encode(),
			json.dumps([_ACTIVITY, second]).encode(),
			_fit_zip(),
			_fit_zip(),
			json.dumps([]).encode(),
		]
		client, calls = self._client(responses)

		first_page = client.fetch_activity_summaries(cursor=None, limit=2)
		second_page = client.fetch_activity_summaries(
			cursor="2026-12-02T12:00:00+00:00|1002", limit=2
		)

		self.assertFalse(first_page.done)
		self.assertTrue(second_page.done)
		self.assertEqual(["2"], parse_qs(urlparse(calls[4][0].full_url).query)["start"])
		self.assertEqual((), second_page.activities)

	def test_filters_activities_at_or_before_existing_cursor(self) -> None:
		responses = [
			_TOKEN.encode(),
			json.dumps([_ACTIVITY]).encode(),
			_fit_zip(),
		]
		client, _ = self._client(responses)

		page = client.fetch_activity_summaries(
			cursor="2026-12-01T12:00:00+00:00|1001", limit=20
		)

		self.assertEqual((), page.activities)
		self.assertTrue(page.done)

	def test_expired_access_token_is_regenerated_once_and_request_retried(self) -> None:
		expired = HTTPError("https://personal.connectapi.garmin.com/activities", 401, "expired", {}, BytesIO())
		responses = [
			_TOKEN.encode(),
			expired,
			b"replacement-token",
			json.dumps([]).encode(),
		]
		client, calls = self._client(responses)

		page = client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertEqual((), page.activities)
		self.assertEqual("POST", calls[2][0].method)
		self.assertEqual("Bearer replacement-token", calls[3][0].get_header("Authorization"))

	def test_nonretryable_http_error_does_not_leak_key_or_token(self) -> None:
		error = HTTPError("url", 403, "forbidden", {}, BytesIO(b"private detail"))
		client, _ = self._client([_TOKEN.encode(), error])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertFalse(raised.exception.retryable)
		self.assertNotIn(_API_KEY, str(raised.exception))
		self.assertNotIn(_TOKEN, str(raised.exception))

	def test_rate_limit_is_retryable_without_persisting_response_body(self) -> None:
		error = HTTPError("url", 429, "rate limited", {}, BytesIO(b"sensitive response"))
		client, _ = self._client([_TOKEN.encode(), error])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertTrue(raised.exception.retryable)
		self.assertNotIn("sensitive response", str(raised.exception))

	def test_transient_network_error_is_retryable(self) -> None:
		client, _ = self._client([_TOKEN.encode(), OSError("private transport detail")])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertTrue(raised.exception.retryable)
		self.assertNotIn("private transport detail", str(raised.exception))

	def test_invalid_activity_response_fails_without_leaking_payload(self) -> None:
		client, _ = self._client([_TOKEN.encode(), b"{\"private\":true}"])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertEqual("invalid_activity_response", raised.exception.code)
		self.assertNotIn("private", str(raised.exception))

	def test_missing_activity_time_fails_without_downloading_file(self) -> None:
		bad_activity = {"activityId": 123}
		client, calls = self._client([_TOKEN.encode(), json.dumps([bad_activity]).encode()])

		with self.assertRaises(SyncError) as raised:
			client.fetch_activity_summaries(cursor=None, limit=20)

		self.assertEqual("missing_activity_time", raised.exception.code)
		self.assertEqual(2, len(calls))

	def test_api_response_size_limit_is_enforced(self) -> None:
		client, _ = self._client([_TOKEN.encode()])
		client._access_token = _TOKEN

		with self.assertRaises(SyncError) as raised:
			client._get_bytes(
				"https://personal.connectapi.garmin.com/test",
				accept="application/json",
				max_bytes=1,
			)

		self.assertEqual("garmin_response_too_large", raised.exception.code)

	def test_zip_without_one_fit_member_fails_closed(self) -> None:
		buffer = BytesIO()
		with zipfile.ZipFile(buffer, "w") as archive:
			archive.writestr("readme.txt", "not a FIT file")
		client, _ = self._client([
			_TOKEN.encode(), json.dumps([_ACTIVITY]).encode(), buffer.getvalue()
		])

		with self.assertRaises(SyncError):
			client.fetch_activity_summaries(cursor=None, limit=20)


class GarminActivityImportTests(unittest.TestCase):
	def setUp(self) -> None:
		self.temporary_directory = tempfile.TemporaryDirectory()
		self.root = Path(self.temporary_directory.name)
		self.connection = connect_database(self.root / "training.sqlite3")
		apply_migrations(self.connection)
		self.clock = lambda: datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

	def tearDown(self) -> None:
		self.connection.close()
		self.temporary_directory.cleanup()

	def _messages(self) -> tuple[FitMessage, ...]:
		started = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
		return (
			FitMessage("file_id", {"type": "activity", "serial_number": 5, "time_created": started}),
			FitMessage("session", {
				"sport": "running", "start_time": started, "timestamp": started,
				"total_timer_time": 120.0, "total_distance": 300.0,
			}),
			FitMessage("lap", {
				"start_time": started, "total_timer_time": 120.0, "total_distance": 300.0,
			}),
			FitMessage("record", {
				"timestamp": started, "heart_rate": 140, "distance": 0.0,
			}),
		)

	def _summary(self, fit_content: bytes = b"fit bytes") -> GarminActivitySummary:
		return GarminActivitySummary(
			external_id="1001",
			updated_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
			payload=_ACTIVITY,
			fit_content=fit_content,
		)

	def test_sync_retains_fit_and_normalizes_activity_laps_and_samples(self) -> None:
		client = _StubClient([GarminActivityPage((self._summary(),), done=True)])
		handler = GarminActivityHandler(
			RawArtifactStore(self.root / "raw"), timezone="America/Toronto", clock=self.clock
		)
		with patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._messages()):
			report = SyncRunner(self.connection, clock=self.clock, sleeper=lambda _: None).run(
				GarminActivityAdapter(client), handler
			)

		self.assertEqual(SyncStatus.COMPLETED, report.status)
		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM laps").fetchone()[0])
		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM activity_samples").fetchone()[0])
		raw = self.connection.execute(
			"SELECT source, external_id, record_kind, storage_path FROM raw_source_records WHERE source='garmin' AND record_kind='activity_file'"
		).fetchone()
		self.assertEqual(("garmin", "1001", "activity_file"), tuple(raw[:3]))
		self.assertEqual(b"fit bytes", Path(raw["storage_path"]).read_bytes())
		self.assertEqual(1, self.connection.execute(
			"SELECT COUNT(*) FROM raw_source_records WHERE source='garmin' AND record_kind='activity_summary'"
		).fetchone()[0])
		source_reference = self.connection.execute(
			"SELECT external_id, raw_record_id FROM source_references WHERE source='garmin'"
		).fetchone()
		self.assertEqual("1001", source_reference["external_id"])
		self.assertIsNotNone(source_reference["raw_record_id"])

	def test_reimport_is_idempotent_for_raw_artifact_and_normalized_records(self) -> None:
		handler = GarminActivityHandler(
			RawArtifactStore(self.root / "raw"), timezone="UTC", clock=self.clock
		)
		with patch("trainingos.ingestion.fit.read_fit_messages", return_value=self._messages()):
			for _ in range(2):
				client = _StubClient([GarminActivityPage((self._summary(),), done=True)])
				SyncRunner(self.connection, clock=self.clock, sleeper=lambda _: None).run(
					GarminActivityAdapter(client), handler
				)

		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM raw_source_records WHERE source='garmin' AND record_kind='activity_file'").fetchone()[0])

	def test_failed_fit_parse_does_not_advance_cursor(self) -> None:
		client = _StubClient([GarminActivityPage((self._summary(),), done=True)])
		handler = GarminActivityHandler(
			RawArtifactStore(self.root / "raw"), timezone="UTC", clock=self.clock
		)
		with patch(
			"trainingos.ingestion.fit.read_fit_messages",
			side_effect=SyncError("fit_parse_failed", "sanitized parse failure"),
		):
			report = SyncRunner(self.connection, clock=self.clock, sleeper=lambda _: None).run(
				GarminActivityAdapter(client), handler
			)

		self.assertEqual(SyncStatus.FAILED, report.status)
		self.assertIsNone(self.connection.execute("SELECT cursor FROM sync_checkpoints WHERE source='garmin'").fetchone())
		self.assertEqual(0, self.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])

	def test_successful_records_before_later_failure_remain_committed(self) -> None:
		first = self._summary()
		second_payload = {**_ACTIVITY, "activityId": 1002, "startTimeGMT": "2026-12-02 12:00:00"}
		second = GarminActivitySummary(
			external_id="1002",
			updated_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
			payload=second_payload,
			fit_content=b"bad fit bytes",
		)
		client = _StubClient([GarminActivityPage((first, second), done=True)])
		handler = GarminActivityHandler(
			RawArtifactStore(self.root / "raw"), timezone="UTC", clock=self.clock
		)
		with patch(
			"trainingos.ingestion.fit.read_fit_messages",
			side_effect=(self._messages(), SyncError("fit_parse_failed", "sanitized parse failure")),
		):
			report = SyncRunner(self.connection, clock=self.clock, sleeper=lambda _: None).run(
				GarminActivityAdapter(client), handler
			)

		self.assertEqual(SyncStatus.FAILED, report.status)
		self.assertEqual(1, self.connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
		checkpoint = self.connection.execute("SELECT cursor FROM sync_checkpoints WHERE source='garmin'").fetchone()["cursor"]
		self.assertIn("1001", checkpoint)


class _StubClient:
	def __init__(self, pages: list[GarminActivityPage]) -> None:
		self.pages = list(pages)

	def fetch_activity_summaries(self, cursor, limit):
		return self.pages.pop(0)


if __name__ == "__main__":
	unittest.main()
