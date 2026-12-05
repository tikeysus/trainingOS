# TrainingOS Agent Guide

## Product

TrainingOS is a local-first running platform for reviewing training history,
training blocks, and recovery. The dashboard reserves space for a future race
plan. The local coach answers questions using evidence stored in the local
database.

## Current Workflow

- SQLite is the durable store. The default database is
  `~/.local/share/trainingos/trainingos.sqlite3`.
- Garmin account exports and manual FIT files are supported import paths. The
  account-export preview importer defaults to
  `~/.local/share/trainingos/previews/garmin-export.sqlite3`, separate from the
  main database.
- The export importer currently handles FIT activities and recognized Garmin
  sleep/daily wellness JSON. A completed import may contain no health days if
  the export's files are unsupported; report that gap rather than implying
  recovery data was imported.
- Garmin exports may contain nested ZIPs with thousands of entries. Preserve
  archive safety limits and the large-export regression test when changing
  FIT discovery.
- The dashboard is served by `trainingos.coach_web` on port 8765. It reads
  local SQLite data only and works without an AI key. Charts support
  hover inspection, drag panning, wheel zoom, and Shift+wheel horizontal pan.
- Coach responses use OpenRouter and require `TRAININGOS_OPENROUTER_API_KEY`. Keep model
  calls out of numeric analytics and dashboard facts.

See `README.md` for import, refresh, dashboard, and sync commands.

## Data and Architecture

Keep the existing boundaries:

`source adapters -> normalization -> SQLite -> derived metrics/retrieval -> UI/coach`

- Keep vendor formats inside ingestion adapters; map them to stable internal
  models.
- Retain raw source artifacts when practical. Record source identifiers,
  timestamps, timezone, units, and provenance.
- Make imports idempotent, resumable, and auditable. Preserve checkpoints and
  successful records when a later record fails.
- Use explicit units and timezone-aware timestamps. Avoid silent conversions.
- Keep analytics deterministic and version formulas so results can be
  reproduced. Store evidence and caveats for estimates.
- Keep dashboard and coach queries local; do not make stored facts depend on
  live Garmin, weather, or model-provider requests.
- Protect credentials and personal health/location data. Never commit exports,
  raw artifacts, credentials, or other private data.

Current data domains include activities and FIT samples, supported daily health
records, user notes, training summaries, derived metrics, and retrieval
documents. Add new data only through the existing domain and storage layers.

## Coach Behavior

- Ground answers in retrieved local evidence and distinguish observed facts,
  computed estimates, and model interpretation.
- Include relevant dates, uncertainty, and data gaps. Avoid false precision or
  unsupported causal claims.
- Do not send raw Garmin/FIT history wholesale to the model. Retrieve concise,
  relevant summaries and evidence; explain scope when it affects confidence.
- Treat injury and health guidance as informational, not medical diagnosis.

## Engineering

- Follow established package boundaries and conventions; keep changes scoped.
- Add focused regression tests for ingestion, normalization, migrations,
  analytics, and provider behavior. Use sanitized fixtures.
- Document assumptions for physiological formulas and race projections.
- Avoid new infrastructure, abstractions, or dependencies without a clear need.
- Consult `docs/architecture.md`, `docs/storage.md`, `docs/analytics.md`, and
  `docs/coach.md` for detailed contracts.
