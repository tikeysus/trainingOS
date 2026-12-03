"""Read-only local dashboard data assembled from persisted TrainingOS evidence."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

WEEKLY_METRICS = {
    "weekly_distance": "distance",
    "weekly_long_run": "long_run",
    "marathon_pace_volume": "marathon_pace_volume",
}
RECOVERY_METRICS = ("sleep_duration", "hrv_overnight", "resting_heart_rate")


def dashboard_payload(
    connection: sqlite3.Connection,
    *,
    weeks: int = 12,
) -> dict[str, Any]:
    """Return compact chart data; preserve source units and missing observations."""
    if isinstance(weeks, bool) or not isinstance(weeks, int) or not 1 <= weeks <= 104:
        raise ValueError("weeks must be an integer between 1 and 104")

    evidence = connection.execute(
        """
        SELECT metric_key, metric_value, unit, window_start, window_end, quality
        FROM metric_evidence
        WHERE metric_key IN ('weekly_distance', 'weekly_long_run', 'marathon_pace_volume')
        ORDER BY window_start DESC, metric_key
        """
    ).fetchall()
    grouped: dict[str, dict[str, Any]] = {}
    for row in evidence:
        week_start = str(row["window_start"])[:10]
        slot = grouped.setdefault(
            week_start,
            {
                "week_start": week_start,
                "week_end": str(row["window_end"])[:10],
                "distance": None,
                "long_run": None,
                "marathon_pace_volume": None,
            },
        )
        metric_value = {
            "value": float(row["metric_value"]),
            "unit": row["unit"],
        }
        if row["quality"] is not None:
            metric_value["quality"] = float(row["quality"])
        slot[WEEKLY_METRICS[row["metric_key"]]] = metric_value
    week_rows = [grouped[key] for key in sorted(grouped)[-weeks:]]

    health_date = connection.execute(
        "SELECT MAX(local_date) FROM daily_health"
    ).fetchone()[0]
    recovery: dict[str, list[dict[str, Any]]] = {metric: [] for metric in RECOVERY_METRICS}
    recovery_window: dict[str, str | None] = {"start": None, "end": None}
    if health_date is not None:
        end_date = date.fromisoformat(str(health_date))
        start_date = end_date - timedelta(days=89)
        recovery_window = {"start": start_date.isoformat(), "end": end_date.isoformat()}
        rows = connection.execute(
            """
            SELECT dh.local_date, mv.metric_key, mv.metric_value, mv.unit
            FROM daily_health AS dh
            JOIN metric_values AS mv ON mv.owner_record_id = dh.record_id
            WHERE dh.local_date >= ? AND dh.local_date <= ?
              AND mv.metric_status = 'measured'
              AND mv.metric_key IN ('sleep_duration', 'hrv_overnight', 'resting_heart_rate')
            ORDER BY dh.local_date, mv.metric_key
            """,
            (start_date.isoformat(), end_date.isoformat()),
        ).fetchall()
        for row in rows:
            recovery[row["metric_key"]].append(
                {
                    "date": row["local_date"],
                    "value": float(row["metric_value"]),
                    "unit": row["unit"],
                }
            )

    block_row = connection.execute(
        """
        SELECT goal, start_date, race_date, ended_at
        FROM training_blocks
        ORDER BY start_date DESC, race_date DESC, record_id
        LIMIT 1
        """
    ).fetchone()
    block = (
        None
        if block_row is None
        else {
            "goal": block_row["goal"],
            "start_date": block_row["start_date"],
            "race_date": block_row["race_date"],
            "ended_at": block_row["ended_at"],
        }
    )
    activity_count, latest_activity = connection.execute(
        "SELECT COUNT(*), MAX(started_at) FROM activities"
    ).fetchone()
    has_data = bool(week_rows or any(recovery.values()) or activity_count)
    return {
        "status": "ready" if has_data else "empty",
        "weeks": week_rows,
        "recovery": recovery,
        "recovery_window": recovery_window,
        "block": block,
        "plan": {
            "available": False,
            "message": "No training plan imported yet. Space is reserved for your May marathon plan.",
        },
        "activity_count": int(activity_count),
        "latest_activity": latest_activity,
    }
