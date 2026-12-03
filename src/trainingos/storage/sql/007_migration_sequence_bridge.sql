-- Version 7 was skipped when metric value index migrations were introduced.
-- Keep an explicit no-op so new databases retain the migration chain invariant.
SELECT 1;
