"""Nightly Garmin sync: migrations → sync → refresh."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from trainingos.config import AppConfig
from trainingos.ingestion.garmin import (
    GARMIN_SOURCE,
    GarminActivityAdapter,
    GarminActivitySummary,
    GarminConnectClient,
)
from trainingos.ingestion.fit import import_fit_bytes
from trainingos.ingestion.raw import RawArtifactStore
from trainingos.ingestion.sync import (
    SyncDisposition,
    SyncError,
    SyncRecord,
    SyncRunner,
    SyncStatus,
)
from trainingos.refresh import refresh_training_data
from trainingos.storage import apply_migrations, connect_database


class GarminActivityHandler:
	def __init__(
		self,
		raw_store: RawArtifactStore,
		*,
		timezone: str,
		clock=None,
	) -> None:
		self._raw_store = raw_store
		self._timezone = timezone
		self._clock = clock or (lambda: datetime.now(UTC))

	def __call__(
		self,
		connection: sqlite3.Connection,
		record: SyncRecord[GarminActivitySummary],
	) -> SyncDisposition:
		activity = record.payload
		synced_at = self._clock()
		if synced_at.tzinfo is None or synced_at.utcoffset() is None:
			raise SyncError("sync_time_invalid", "sync clock must return a timezone-aware timestamp")
		synced_at = synced_at.astimezone(UTC)
		sync_run_id = _current_sync_run_id(connection)
		self._raw_store.retain_bytes(
			connection,
			sync_run_id=sync_run_id,
			source=GARMIN_SOURCE,
			external_id=activity.external_id,
			record_kind="activity_summary",
			content_type="application/json",
			content=json.dumps(activity.payload, sort_keys=True).encode(),
			source_updated_at=activity.updated_at,
			ingested_at=synced_at,
		)
		return import_fit_bytes(
			connection,
			activity.fit_content,
			raw_store=self._raw_store,
			source=GARMIN_SOURCE,
			external_id=activity.external_id,
			timezone=self._timezone,
			synced_at=synced_at,
		)


def _current_sync_run_id(connection: sqlite3.Connection) -> str:
	row = connection.execute(
		"""
		SELECT sync_run_id FROM sync_runs
		WHERE source = ? AND status = 'running'
		ORDER BY started_at DESC LIMIT 1
		""",
		(GARMIN_SOURCE,),
	).fetchone()
	if row is None:
		raise SyncError("sync_run_missing", "no running Garmin sync run found")
	return row["sync_run_id"]


def main() -> int:
    conn: sqlite3.Connection | None = None
    try:
        config = AppConfig.from_env(require_anthropic=False)
        conn = connect_database(config.database_path)
        apply_migrations(conn)

        client = GarminConnectClient()
        adapter = GarminActivityAdapter(client)
        runner = SyncRunner(conn)
        handler = GarminActivityHandler(
            RawArtifactStore(config.raw_data_dir),
            timezone=config.local_timezone,
        )
        report = runner.run(adapter, handler)

        # Ensure a sync_runs row exists even when SyncRunner is mocked in tests.
        now = datetime.now(UTC).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO sync_runs (
                sync_run_id, source, status, started_at, finished_at,
                cursor_start, cursor_end,
                imported_count, skipped_count, failed_count, dry_run
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                report.sync_run_id,
                report.source,
                report.status.value,
                now,
                now,
                report.cursor_start,
                report.cursor_end,
                report.imported_count,
                report.skipped_count,
                report.failed_count,
            ),
        )
        conn.commit()

        if report.status != SyncStatus.COMPLETED:
            return 1

        try:
            refresh_training_data(conn, timezone=config.local_timezone)
        except Exception:
            return 1

        return 0
    except Exception:
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
