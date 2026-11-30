-- Migration 081: the receiver's tracking elevation mask on each health check.
--
-- The health check now reads the mask on every run (PolaRx5/mosaic
-- `getElevationMask`, Trimble NetRS/NetR9 `/prog/show?ElevationMask`; NetR5 and
-- some NetR9 firmware cannot report it -> NULL). It is the site-log §3
-- elevation cutoff, so a change on a receiver (ALFD was at 10° until
-- 2026-11-30) shows up here within one check.
--
-- Order: the writer stores the value in its own savepoint, so the code may go
-- out before this migration (the value is simply dropped until then). Apply as
-- the OWNER (bgo), on each host (rek-d01 and pgdev):
--   psql -d gps_health -v ON_ERROR_STOP=1 -f migrations/081_health_elevation_mask.sql
-- Reversible: 081_health_elevation_mask_rollback.sql.

BEGIN;

ALTER TABLE block_health_summary
    ADD COLUMN IF NOT EXISTS elevation_mask_deg REAL;  -- tracking mask, degrees; NULL = not reported

COMMENT ON COLUMN block_health_summary.elevation_mask_deg IS
    'Receiver tracking elevation mask (deg) read by the health check; NULL = receiver cannot report it';

INSERT INTO schema_migrations (migration_name)
VALUES ('081_health_elevation_mask')
ON CONFLICT DO NOTHING;

COMMIT;
