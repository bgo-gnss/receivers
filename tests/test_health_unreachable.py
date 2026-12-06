"""An unreachable PolaRX5 must not read "healthy".

SVIE, 2026-12-06: the router stopped answering from ~03:00 UTC. Every 5-minute
check then decoded the newest local status file (02:00) and

* reported "healthy": the failed ping was recorded as status "failed", which
  build_health_status does not know and dropped as UNKNOWN;
* wrote the summary row, and the offline ping row, at that file's epoch
  (02:59), upserting the same old row, so Grafana kept showing the last live
  "healthy" row and SVIE's failed pings disappeared.
"""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, List, Tuple
from unittest.mock import Mock, patch

from receivers.health.check_time import check_time
from receivers.health.connectivity_writer import ConnectivityWriter
from receivers.health.db_writer import HealthDatabaseWriter
from receivers.septentrio.polarx5 import PolaRX5

SBF_EPOCH = "2026-12-06T02:59:45+00:00"  # SVIE's last status file
CHECKED_AT = "2026-12-06T22:38:06+00:00"

# What the 02:00 status file decoded to: a perfectly healthy receiver.
STALE_SBF = {
    "metrics": {
        "power": {"voltage": 11.9, "status": "ok", "timestamp": SBF_EPOCH},
        "cpu_load": {"value": 20, "status": "ok"},
    },
    "data_quality": {},
}


def _ping(accessible: bool) -> Mock:
    return Mock(
        accessible=accessible,
        response_time_ms=120.0 if accessible else None,
        details={"packet_loss": 0 if accessible else 100},
        error_message=None if accessible else "100% packet loss",
    )


def _svie() -> PolaRX5:
    return PolaRX5(
        "SVIE", {"router": {"ip": "10.6.1.87"}, "receiver": {"ftpport": "2160"}}
    )


def _check(pings: List[bool]) -> Tuple[dict, Mock]:
    checker = Mock()
    checker.check_ping.side_effect = [_ping(p) for p in pings]
    rx = _svie()
    extractor = Mock()
    extractor._check_port_status.return_value = {
        n: {"status": "ok", "open": True} for n in ("ftp", "http", "control")
    }
    extractor.extract_health_data.return_value = {
        "metrics": {"cpu_load": {"value": 5, "status": "ok"}},
        "data_quality": {},
    }
    with (
        patch(
            "receivers.health.connection_checker.ConnectionChecker",
            return_value=checker,
        ),
        patch(
            "receivers.health.polarx5_tcp_extractor.PolaRX5TCPExtractor",
            return_value=extractor,
        ),
        patch.object(rx, "_get_health_from_sbf_files", return_value=STALE_SBF),
    ):
        return rx.get_health_status(), checker


# --- the verdict -------------------------------------------------------------


def test_unreachable_station_with_a_healthy_old_file_is_critical() -> None:
    health, checker = _check([False, False])
    assert health["overall_status"] == "critical"
    assert health["connection"]["router_ping"]["status"] == "critical"
    assert health["connection"]["router_ping"]["accessible"] is False
    # The sample is still the old file's, and says so.
    assert health["timestamp"] == SBF_EPOCH
    assert health["extraction_metadata"]["data_source"] == "sbf_file"


def test_failed_ping_is_retried_once_before_the_verdict() -> None:
    _, checker = _check([False, False])
    assert checker.check_ping.call_count == 2


def test_a_ping_that_recovers_on_retry_is_not_critical() -> None:
    health, checker = _check([False, True])
    assert checker.check_ping.call_count == 2
    assert health["connection"]["router_ping"]["status"] == "ok"
    assert health["overall_status"] != "critical"


def test_reachable_station_pings_once() -> None:
    _, checker = _check([True])
    assert checker.check_ping.call_count == 1


# --- the timestamps ----------------------------------------------------------


def test_check_time_prefers_the_real_read_time() -> None:
    hd = {
        "timestamp": SBF_EPOCH,
        "extraction_metadata": {"extraction_time": CHECKED_AT},
    }
    assert check_time(hd) == CHECKED_AT
    assert check_time({"timestamp": CHECKED_AT}) == CHECKED_AT  # live path


class _Cursor:
    def __init__(self, calls: List[Tuple[str, Any]]) -> None:
        self.calls = calls

    def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))


class _Conn:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, Any]] = []

    @contextmanager
    def cursor(self):
        yield _Cursor(self.calls)

    def commit(self) -> None:
        pass


def _ts_of(calls: List[Tuple[str, Any]], table: str) -> datetime:
    (params,) = [p for s, p in calls if f"INSERT INTO {table}" in s]
    return params[1]


def test_summary_is_written_at_check_time_and_power_at_the_sample_epoch() -> None:
    health, _ = _check([False, False])
    health["extraction_metadata"]["extraction_time"] = CHECKED_AT

    w = HealthDatabaseWriter.__new__(HealthDatabaseWriter)
    w._conn = _Conn()
    import logging

    w.logger = logging.getLogger("test")
    with (
        patch.object(w, "_ensure_station", return_value=True),
        patch.object(w, "_update_station_identity"),
    ):
        assert w.write_health_data(health) is True

    assert _ts_of(w._conn.calls, "block_health_summary") == datetime.fromisoformat(
        CHECKED_AT
    )
    assert _ts_of(w._conn.calls, "block_power_status") == datetime.fromisoformat(
        SBF_EPOCH
    )


def test_offline_ping_row_is_written_at_check_time() -> None:
    health, _ = _check([False, False])
    health["extraction_metadata"]["extraction_time"] = CHECKED_AT
    cw = ConnectivityWriter.__new__(ConnectivityWriter)
    import logging

    cw.logger = logging.getLogger("test")
    assert cw._extract_timestamp(health) == datetime.fromisoformat(CHECKED_AT)
    assert cw._extract_timestamp({}).tzinfo == UTC
