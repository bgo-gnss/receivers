-- Rollback 081 — drop the elevation-mask column. The writer tolerates its
-- absence (own savepoint), so no code revert is needed first.

BEGIN;
ALTER TABLE block_health_summary DROP COLUMN IF EXISTS elevation_mask_deg;
DELETE FROM schema_migrations WHERE migration_name = '081_health_elevation_mask';
COMMIT;
