-- Verify migration 081 — behavioural, inside a rolled-back transaction.

\set ON_ERROR_STOP on

SELECT CASE WHEN count(*) = 1 THEN 'PASS'
            ELSE 'FAIL: migration row missing' END AS migration_recorded
FROM schema_migrations WHERE migration_name = '081_health_elevation_mask';

SELECT CASE WHEN data_type = 'real' AND is_nullable = 'YES' THEN 'PASS'
            ELSE 'FAIL: elevation_mask_deg missing or wrong type' END AS column_ok
FROM information_schema.columns
WHERE table_name = 'block_health_summary' AND column_name = 'elevation_mask_deg';

BEGIN;
-- sid references stations; borrow a real station inside the rolled-back tx.
INSERT INTO block_health_summary (sid, ts, overall_status)
SELECT sid, '1999-01-03T10:00:00+00', 'healthy' FROM stations ORDER BY sid LIMIT 1;
UPDATE block_health_summary SET elevation_mask_deg = 0
WHERE ts = '1999-01-03T10:00:00+00';
SELECT CASE WHEN elevation_mask_deg = 0 THEN 'PASS'
            ELSE 'FAIL: value not stored' END AS written
FROM block_health_summary WHERE ts = '1999-01-03T10:00:00+00';
ROLLBACK;
