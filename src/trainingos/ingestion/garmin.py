"""Official Garmin Connect Personal API adapter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen

from trainingos.ingestion.fit import MAX_ZIP_MEMBER_BYTES, extract_fit_content
from trainingos.ingestion.sync import SyncError, SyncPage, SyncRecord

GARMIN_SOURCE = "garmin"
GARMIN_API_KEY_ENV = "TRAININGOS_GARMIN_API_KEY"
GARMIN_KEYCHAIN_SERVICE = "trainingos-garmin-api-key"
GARMIN_API_BASE_URL = "https://personal.connectapi.garmin.com/"
GARMIN_TOKEN_PATH = "personalapitoken-service/personal-api/personal-api-key/token"
GARMIN_ACTIVITY_SEARCH_PATH = "activitylist-service/activities/search/activities"
GARMIN_ACTIVITY_FILE_PATH = "download-service/files/activity/"
GARMIN_REQUEST_TIMEOUT_SECONDS = 30
GARMIN_MAX_JSON_RESPONSE_BYTES = 25 * 1024 * 1024


class GarminClient(Protocol):
	def fetch_activity_summaries(
		self,
		cursor: str | None,
		limit: int,
	) -> GarminActivityPage: ...


@dataclass(frozen=True, slots=True)
class GarminActivitySummary:
	external_id: str
	updated_at: datetime
	payload: dict[str, object]
	fit_content: bytes = b""

	def __post_init__(self) -> None:
		if not self.external_id or not self.external_id.strip():
			raise ValueError("external_id must not be blank")
		if self.updated_at.tzinfo is None or self.updated_at.utcoffset() is None:
			raise ValueError("updated_at must be timezone-aware")


@dataclass(frozen=True, slots=True)
class GarminActivityPage:
	activities: tuple[GarminActivitySummary, ...]
	done: bool


class GarminConnectClient:
	"""Personal API client with per-run pagination and short-lived token refresh."""

	def __init__(
		self,
		api_key: str | None = None,
		*,
		opener: Callable[..., object] | None = None,
	) -> None:
		self._api_key = (api_key or os.environ.get(GARMIN_API_KEY_ENV, "")).strip()
		if not self._api_key:
			self._api_key = _load_keychain_api_key()
		if not self._api_key:
			raise ValueError(f"{GARMIN_API_KEY_ENV} must be set and non-empty")
		self._opener = opener or urlopen
		self._access_token: str | None = None
		self._pagination_started = False
		self._initial_cursor: str | None = None
		self._offset = 0
		self._seen_ids: set[str] = set()

	def fetch_activity_summaries(
		self,
		cursor: str | None,
		limit: int,
	) -> GarminActivityPage:
		if limit < 1:
			raise ValueError("limit must be at least 1")
		if not self._pagination_started:
			self._pagination_started = True
			self._initial_cursor = cursor
			self._offset = 0
			self._seen_ids.clear()

		start_date = _cursor_overlap_date(self._initial_cursor)
		while True:
			query: dict[str, str | int] = {
				"start": self._offset,
				"limit": limit,
				"sortBy": "startLocal",
				"sortOrder": "asc",
			}
			if start_date is not None:
				query["startDate"] = start_date.isoformat()
			url = urljoin(GARMIN_API_BASE_URL, GARMIN_ACTIVITY_SEARCH_PATH)
			payload = self._get_json(f"{url}?{urlencode(query)}")
			if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
				raise SyncError("invalid_activity_response", "Garmin activity response was invalid")
			done = len(payload) < limit
			if not payload:
				return GarminActivityPage(activities=(), done=True)

			mapped = sorted((self._map(item) for item in payload), key=_activity_order)
			new_activities = []
			page_seen_ids: set[str] = set()
			for activity in mapped:
				if activity.external_id in self._seen_ids or activity.external_id in page_seen_ids:
					continue
				page_seen_ids.add(activity.external_id)
				if self._initial_cursor is not None and not _cursor_is_after(
					self._initial_cursor, _activity_cursor(activity)
				):
					continue
				fit_content = self._download_activity_file(activity.external_id)
				new_activities.append(
					GarminActivitySummary(
						external_id=activity.external_id,
						updated_at=activity.updated_at,
						payload=activity.payload,
						fit_content=fit_content,
					)
				)
			self._offset += len(payload)
			self._seen_ids.update(page_seen_ids)
			if new_activities:
				return GarminActivityPage(tuple(new_activities), done=done)
			if done:
				return GarminActivityPage(activities=(), done=True)

	def _map(self, raw: dict[str, object]) -> GarminActivitySummary:
		activity_id = raw.get("activityId")
		if activity_id is None or not str(activity_id).strip():
			raise SyncError("missing_activity_id", "Garmin activity missing activityId")
		start_time = raw.get("startTimeGMT")
		if not isinstance(start_time, str):
			raise SyncError("missing_activity_time", "Garmin activity missing startTimeGMT")
		try:
			updated_at = _parse_garmin_timestamp(start_time)
		except ValueError as error:
			raise SyncError("invalid_activity_time", "Garmin activity timestamp was invalid") from error
		return GarminActivitySummary(
			external_id=str(activity_id),
			updated_at=updated_at,
			payload=raw,
		)

	def _download_activity_file(self, activity_id: str) -> bytes:
		url = urljoin(GARMIN_API_BASE_URL, GARMIN_ACTIVITY_FILE_PATH + activity_id)
		content = self._get_bytes(
			url,
			accept="application/zip, application/x-zip-compressed, application/octet-stream",
			max_bytes=MAX_ZIP_MEMBER_BYTES,
		)
		return extract_fit_content(content)

	def _get_json(self, url: str) -> object:
		content = self._get_bytes(
			url,
			accept="application/json",
			max_bytes=GARMIN_MAX_JSON_RESPONSE_BYTES,
		)
		try:
			return json.loads(content)
		except (json.JSONDecodeError, UnicodeDecodeError) as error:
			raise SyncError("invalid_garmin_json", "Garmin returned invalid JSON") from error

	def _get_bytes(self, url: str, *, accept: str, max_bytes: int) -> bytes:
		if self._access_token is None:
			self._access_token = self._obtain_access_token()
		for attempt in range(2):
			try:
				return self._request_bytes(
					url,
					method="GET",
					headers={
						"Authorization": f"Bearer {self._access_token}",
						"Accept": accept,
					},
					max_bytes=max_bytes,
				)
			except _GarminHttpStatus as error:
				if error.status == 401 and attempt == 0:
					self._access_token = self._obtain_access_token()
					continue
				raise _http_sync_error(error.status) from None
		raise SyncError("auth_failed", "Garmin authorization failed")

	def _obtain_access_token(self) -> str:
		url = urljoin(GARMIN_API_BASE_URL, GARMIN_TOKEN_PATH)
		try:
			content = self._request_bytes(
				url,
				method="POST",
				headers={"Authorization": f"ApiKey {self._api_key}"},
				max_bytes=1024 * 1024,
			)
		except _GarminHttpStatus as error:
			if error.status in (401, 403):
				raise SyncError("auth_failed", "Garmin API key was rejected") from None
			raise _http_sync_error(error.status) from None
		text = content.decode("utf-8", errors="strict").strip()
		try:
			decoded = json.loads(text)
		except json.JSONDecodeError:
			decoded = text
		if isinstance(decoded, dict):
			token = decoded.get("access_token") or decoded.get("token")
		elif isinstance(decoded, str):
			token = decoded
		else:
			token = None
		if not isinstance(token, str) or not token.strip():
			raise SyncError("invalid_token_response", "Garmin token response was invalid")
		return token.strip()

	def _request_bytes(
		self,
		url: str,
		*,
		method: str,
		headers: dict[str, str],
		max_bytes: int,
	) -> bytes:
		request = Request(url, headers=headers, method=method)
		try:
			with self._opener(request, timeout=GARMIN_REQUEST_TIMEOUT_SECONDS) as response:
				content = response.read(max_bytes + 1)
				if len(content) > max_bytes:
					raise SyncError(
						"garmin_response_too_large",
						"Garmin API response exceeded the allowed size",
					)
				return content
		except HTTPError as error:
			error.close()
			raise _GarminHttpStatus(error.code) from None
		except (URLError, TimeoutError, OSError) as error:
			raise SyncError(
				"garmin_connection_failed",
				"Garmin API connection failed",
				retryable=True,
			) from error


class GarminActivityAdapter:
	source = GARMIN_SOURCE

	def __init__(self, client: GarminClient) -> None:
		self._client = client

	def fetch(
		self,
		cursor: str | None,
		limit: int,
	) -> SyncPage[GarminActivitySummary]:
		page = self._client.fetch_activity_summaries(cursor, limit)
		records = tuple(
			SyncRecord(
				external_id=activity.external_id,
				cursor_after=_activity_cursor(activity),
				payload=activity,
			)
			for activity in page.activities
		)
		return SyncPage(records=records, done=page.done)

	def cursor_is_at_or_after(self, previous: str, candidate: str) -> bool:
		previous_time, previous_id = _split_cursor(previous)
		candidate_time, candidate_id = _split_cursor(candidate)
		return (candidate_time, candidate_id) >= (previous_time, previous_id)


class _GarminHttpStatus(Exception):
	def __init__(self, status: int) -> None:
		super().__init__(status)
		self.status = status


def _http_sync_error(status: int) -> SyncError:
	return SyncError(
		"garmin_http_error",
		f"Garmin API returned HTTP {status}",
		retryable=status == 429 or status >= 500,
	)


def _load_keychain_api_key() -> str:
	if sys.platform != "darwin":
		return ""
	try:
		result = subprocess.run(
			[
				"security",
				"find-generic-password",
				"-s",
				GARMIN_KEYCHAIN_SERVICE,
				"-w",
			],
			check=False,
			capture_output=True,
			text=True,
			timeout=5,
		)
	except (OSError, subprocess.TimeoutExpired):
		return ""
	return result.stdout.strip() if result.returncode == 0 else ""


def _parse_garmin_timestamp(value: str) -> datetime:
	try:
		parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
	except ValueError:
		parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
	if parsed.tzinfo is None or parsed.utcoffset() is None:
		parsed = parsed.replace(tzinfo=UTC)
	return parsed.astimezone(UTC)


def _activity_order(activity: GarminActivitySummary) -> tuple[datetime, str]:
	return activity.updated_at.astimezone(UTC), activity.external_id


def _activity_cursor(activity: GarminActivitySummary) -> str:
	return f"{activity.updated_at.astimezone(UTC).isoformat()}|{activity.external_id}"


def _cursor_is_after(previous: str, candidate: str) -> bool:
	return _split_cursor(candidate) > _split_cursor(previous)


def _cursor_overlap_date(cursor: str | None) -> date | None:
	if cursor is None:
		return None
	parsed, _ = _split_cursor(cursor)
	return parsed.date() - timedelta(days=1)


def _split_cursor(value: str) -> tuple[datetime, str]:
	timestamp, separator, external_id = value.partition("|")
	if not separator or not external_id:
		raise ValueError("invalid Garmin activity cursor")
	try:
		parsed = datetime.fromisoformat(timestamp)
	except ValueError as error:
		raise ValueError("invalid Garmin activity cursor timestamp") from error
	if parsed.tzinfo is None or parsed.utcoffset() is None:
		raise ValueError("invalid Garmin activity cursor timestamp")
	return parsed.astimezone(UTC), external_id
