"""The 5-minute health job must close its HealthDatabaseWriter.

An unclosed writer keeps a primary + mirror (pgdev) connection open until the
garbage collector frees it. At ~180 checks every 5 minutes the scheduler on
rek-d01 held ~70 such idle pairs (77 never-used mirror connections on pgdev,
2026-12-07), which pushed it past 1024 descriptors at the midnight burst.
"""

from unittest.mock import MagicMock, patch

from receivers.scheduling.bulk_scheduler import _status_check_job


def _run(write_ok=True, write_raises=None):
    writer = MagicMock()
    writer.__enter__.return_value = writer
    if write_raises:
        writer.write_health_data.side_effect = write_raises
    else:
        writer.write_health_data.return_value = write_ok
    with (
        patch("receivers.cli.main.get_station_config", return_value={"x": 1}),
        patch("receivers.cli.main.create_receiver", return_value=MagicMock()),
        patch(
            "receivers.health.live_health.gather_comprehensive_health",
            return_value={"station_id": "TEST", "overall_status": "healthy"},
        ),
        patch("receivers.cfg.identity_check.flag_from_health_data"),
        patch("receivers.health.db_writer.HealthDatabaseWriter", return_value=writer),
        patch("receivers.scheduling.bulk_scheduler._write_connectivity_status"),
    ):
        _status_check_job("TEST", send_to_db=True, send_to_icinga=False)
    return writer


def test_writer_is_closed_after_a_write() -> None:
    writer = _run()
    writer.write_health_data.assert_called_once()
    writer.__exit__.assert_called_once()


def test_writer_is_closed_when_the_write_raises() -> None:
    writer = _run(write_raises=RuntimeError("db down"))
    writer.__exit__.assert_called_once()
