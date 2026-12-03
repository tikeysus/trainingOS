"""Import Garmin account-export activities and wellness data into a preview DB."""

from __future__ import annotations

import argparse
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from trainingos.config import AppConfig, DEFAULT_DATABASE_PATH, LOCAL_TIMEZONE_ENV
from trainingos.ingestion.fit import ManualFitAdapter, ManualFitHandler
from trainingos.ingestion.garmin_json import (
    GarminJsonHealthAdapter,
    GarminJsonHealthHandler,
)
from trainingos.ingestion.raw import RawArtifactStore
from trainingos.ingestion.sync import SyncError, SyncReport, SyncRunner, SyncStatus
from trainingos.refresh import refresh_training_data
from trainingos.storage import (
    DatabaseConnectionError,
    apply_migrations,
    connect_database,
)

DEFAULT_PREVIEW_DATABASE = (
    Path.home() / DEFAULT_DATABASE_PATH.parent / "previews" / "garmin-export.sqlite3"
)
DEFAULT_PREVIEW_RAW_DATA_DIR = DEFAULT_PREVIEW_DATABASE.parent / "garmin-export-raw"


@dataclass(frozen=True, slots=True)
class GarminExportImportReport:
    activities: SyncReport
    health: SyncReport
    activity_count: int
    health_day_count: int
    weekly_summary_count: int
    timezone: str
    activity_date_range: tuple[date, date] | None
    health_date_range: tuple[date, date] | None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import Garmin activity and wellness history into a separate local preview database"
    )
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="Garmin account-export ZIP, FIT files, or directories containing export files",
    )
    parser.add_argument("--database", type=Path, help="preview SQLite path")
    parser.add_argument("--raw-data-dir", type=Path, help="directory for retained FIT and JSON artifacts")
    parser.add_argument("--timezone", help="IANA timezone for derived weekly windows")
    args = parser.parse_args(argv)

    paths = tuple(path.expanduser().absolute() for path in args.paths)
    for path in paths:
        if not path.exists():
            parser.error(f"import path does not exist: {path}")
        if not path.is_dir() and path.suffix.lower() not in {".fit", ".zip"}:
            parser.error(f"import path must be a FIT file, ZIP archive, or directory: {path}")

    try:
        config = AppConfig.from_env(require_anthropic=False)
        database_path = (args.database or DEFAULT_PREVIEW_DATABASE).expanduser().resolve()
        raw_data_dir = (args.raw_data_dir or DEFAULT_PREVIEW_RAW_DATA_DIR).expanduser().resolve()
        timezone = args.timezone or (
            config.local_timezone
            if LOCAL_TIMEZONE_ENV in os.environ
            else "America/Toronto"
        )
        try:
            configured_zone = ZoneInfo(timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"timezone must be a valid IANA timezone: {timezone}") from error
        if configured_zone.key != timezone:
            raise ValueError(f"timezone must use its canonical IANA key: {timezone}")
        if database_path == config.database_path.resolve():
            parser.error("preview database must be separate from TRAININGOS_DB_PATH")
        if raw_data_dir == config.raw_data_dir.resolve():
            parser.error("preview raw-data directory must be separate from TRAININGOS_RAW_DATA_DIR")
        if raw_data_dir == database_path:
            parser.error("preview raw-data directory and database must use different paths")
        # Construct adapters before opening SQLite so an invalid ZIP cannot create an empty DB.
        fit_adapter = ManualFitAdapter(paths)
        health_paths = tuple(
            path for path in paths if path.is_dir() or path.suffix.lower() == ".zip"
        )
        health_adapter = GarminJsonHealthAdapter(health_paths)
        fit_page = fit_adapter.fetch(None, 100)
        health_page = health_adapter.fetch(None, 100)
        if not fit_page.records and not health_page.records:
            fit_adapter.close()
            parser.error("no supported FIT activities or Garmin wellness JSON files were found")
    except (DatabaseConnectionError, OSError, SyncError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: error: {error}\n")

    connection: sqlite3.Connection | None = None
    try:
        connection = connect_database(database_path)
        apply_migrations(connection)
        runner = SyncRunner(connection)
        artifact_store = RawArtifactStore(raw_data_dir)
        activity_report = runner.run(
            fit_adapter,
            ManualFitHandler(artifact_store, timezone=timezone),
        )
        health_report = runner.run(
            health_adapter,
            GarminJsonHealthHandler(artifact_store, timezone=timezone),
        )
        if (
            activity_report.status is not SyncStatus.COMPLETED
            or health_report.status is not SyncStatus.COMPLETED
        ):
            _print_sync_failure(parser, activity_report, health_report)

        refresh_training_data(connection, timezone=timezone)
        report = _build_report(connection, activity_report, health_report, timezone=timezone)
        _print_report(database_path, report)
        return 0
    except (DatabaseConnectionError, ValueError, OSError) as error:
        parser.exit(2, f"{parser.prog}: error: {error}\n")
    finally:
        fit_adapter.close()
        if connection is not None:
            connection.close()


def _print_sync_failure(
    parser: argparse.ArgumentParser,
    activities: SyncReport,
    health: SyncReport,
) -> None:
    parser.exit(
        1,
        f"{parser.prog}: error: import failed; activity source={activities.status.value} "
        f"({activities.failed_count} failed), wellness source={health.status.value} "
        f"({health.failed_count} failed). Successful records remain checkpointed; fix the "
        "source error and rerun the same command. Derived data was not refreshed.\n",
    )


def _build_report(
    connection: sqlite3.Connection,
    activities: SyncReport,
    health: SyncReport,
    *,
    timezone: str,
) -> GarminExportImportReport:
    activity_count = int(connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0])
    health_day_count = int(connection.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0])
    weekly_summary_count = int(
        connection.execute("SELECT COUNT(*) FROM weekly_summaries").fetchone()[0]
    )
    activity_range = _date_range(
        connection.execute("SELECT MIN(started_at), MAX(started_at) FROM activities").fetchone(),
        timezone=timezone,
    )
    health_range = _date_range(
        connection.execute("SELECT MIN(local_date), MAX(local_date) FROM daily_health").fetchone()
    )
    return GarminExportImportReport(
        activities=activities,
        health=health,
        activity_count=activity_count,
        health_day_count=health_day_count,
        weekly_summary_count=weekly_summary_count,
        timezone=timezone,
        activity_date_range=activity_range,
        health_date_range=health_range,
    )


def _date_range(
    row: sqlite3.Row,
    *,
    timezone: str | None = None,
) -> tuple[date, date] | None:
    if row[0] is None or row[1] is None:
        return None
    def to_date(value: object) -> date:
        raw = str(value)
        if "T" in raw and timezone is not None:
            return datetime.fromisoformat(raw).astimezone(ZoneInfo(timezone)).date()
        return date.fromisoformat(raw[:10])

    return to_date(row[0]), to_date(row[1])


def _print_report(database_path: Path, report: GarminExportImportReport) -> None:
    print(
        "status=completed "
        f"activity_files_imported={report.activities.imported_count} "
        f"activity_files_skipped={report.activities.skipped_count} "
        f"wellness_files_imported={report.health.imported_count} "
        f"wellness_files_skipped={report.health.skipped_count} "
        f"activities={report.activity_count} health_days={report.health_day_count} "
        f"weekly_summaries={report.weekly_summary_count} "
        f"timezone={report.timezone} "
        f"activity_dates={_format_range(report.activity_date_range)} "
        f"health_dates={_format_range(report.health_date_range)} "
        f"database={database_path}"
    )


def _format_range(value: tuple[date, date] | None) -> str:
    return "none" if value is None else f"{value[0].isoformat()}..{value[1].isoformat()}"


if __name__ == "__main__":
    raise SystemExit(main())
