-- Verify migration 082 behaviourally, inside a rolled-back transaction.
-- Needs one station with a row in station_latest_metrics. It borrows the most
-- recently updated one, gives it SVIN's override, then steps its voltage through
-- every band.

\set ON_ERROR_STOP on

SELECT CASE WHEN count(*) = 1 THEN 'PASS' ELSE 'FAIL: migration row missing' END
       AS migration_recorded
FROM schema_migrations WHERE migration_name = '082_station_voltage_override';

SELECT CASE WHEN count(*) = 6 THEN 'PASS' ELSE 'FAIL: stations columns missing' END
       AS columns_ok
FROM information_schema.columns
WHERE table_name = 'stations'
  AND column_name IN ('voltage_critical_low', 'voltage_warning_low', 'voltage_warning_high',
                      'voltage_critical_high', 'voltage_offset', 'voltage_basis');

BEGIN;
CREATE TEMP TABLE _v082 ON COMMIT DROP AS
SELECT station_id AS sid FROM station_dashboard_data
WHERE voltage IS NOT NULL ORDER BY seconds_since_update NULLS LAST LIMIT 1;

-- Without an override the station keeps its power_type source.
SELECT CASE WHEN d.voltage_thresholds_source <> 'station' AND d.battery_equiv_voltage IS NULL
            THEN 'PASS' ELSE 'FAIL: override leaks without config' END AS no_override
FROM station_dashboard_data d JOIN _v082 ON _v082.sid = d.station_id;

UPDATE stations SET voltage_critical_low = 10.2, voltage_warning_low = 10.6,
       voltage_warning_high = 13.6, voltage_critical_high = 14.6,
       voltage_offset = 1.38, voltage_basis = 'verify'
WHERE sid = (SELECT sid FROM _v082);

-- Move the station's latest power row through the bands.
CREATE TEMP TABLE _bands (v double precision, expect text) ON COMMIT DROP;
INSERT INTO _bands VALUES (11.21, 'ok'), (10.6, 'warning'), (10.4, 'warning'),
                          (10.2, 'critical'), (9.5, 'critical'), (13.7, 'warning'),
                          (14.6, 'critical');

DO $$
DECLARE b record; got text; src text; beq double precision; latest timestamptz;
        station varchar;
BEGIN
  SELECT sid INTO station FROM _v082;
  SELECT max(ts) INTO latest FROM block_power_status WHERE sid = station;
  FOR b IN SELECT * FROM _bands LOOP
    UPDATE block_power_status SET voltage = b.v WHERE sid = station AND ts = latest;
    SELECT voltage_status, voltage_thresholds_source, battery_equiv_voltage
      INTO got, src, beq
      FROM station_dashboard_data WHERE station_id = station;
    IF got IS DISTINCT FROM b.expect OR src <> 'station'
       OR abs(beq - (b.v + 1.38)) > 1e-6 THEN
      RAISE EXCEPTION 'FAIL at % V: voltage_status=% (want %), source=%, beq=%',
        b.v, got, b.expect, src, beq;
    END IF;
  END LOOP;
  RAISE NOTICE 'PASS: voltage_status bands, source and battery_equiv_voltage';
END $$;

ROLLBACK;
