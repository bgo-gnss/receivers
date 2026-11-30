"""The health check reads each receiver's elevation mask and stores it.

The mask is the site-log §3 elevation cutoff. ALFD (NetR9) sat at 10° until
2026-11-30 while the rest of the fleet runs 0°; nothing reported it. Replies
below are the live ones from 2026-11-30.
"""

from contextlib import contextmanager
from typing import Any, List, Tuple
from unittest.mock import patch

import pytest

from receivers.health.db_writer import HealthDatabaseWriter
from receivers.health.trimble_http_extractor import (
    TrimbleHTTPExtractor,
    parse_trimble_elevation_mask,
)
from receivers.septentrio.tcp_client import parse_elevation_mask

SEYD_REPLY = (
    "$R: getElevationMask\r\n  ElevationMask, Tracking, 0\r\n"
    "  ElevationMask, PVT, 10\r\nIP10>"
)


# --- parsers ---------------------------------------------------------------


def test_polarx5_reply_carries_both_masks() -> None:
    assert parse_elevation_mask(SEYD_REPLY) == 0.0
    assert parse_elevation_mask(SEYD_REPLY, "PVT") == 10.0
    assert parse_elevation_mask("$E: Invalid command!\r\nIP10>") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("ElevationMask mask=0\n", 0.0),  # BLEI (NetRS), BLON (NetR9)
        ("ElevationMask mask=10\n", 10.0),  # ALFD before 2026-11-30
        ("ERROR: Unknown Command : show?ElevationMask\n", None),  # NetR5, ALHV
        (None, None),
    ],
)
def test_trimble_reply(text: Any, expected: Any) -> None:
    got = parse_trimble_elevation_mask(text)
    assert (got["tracking_deg"] if got else None) == expected


def test_onboard_station_uses_the_shared_parser() -> None:
    from receivers.cli import onboard_station

    assert onboard_station.parse_elevation_mask is parse_elevation_mask


# --- extractors ------------------------------------------------------------


def test_polarx5_extraction_carries_the_mask_without_a_status() -> None:
    from receivers.health.polarx5_tcp_extractor import PolaRX5TCPExtractor

    ex = PolaRX5TCPExtractor("192.0.2.1", "TEST")
    with (
        patch.object(ex, "_send_sbf_request", return_value=None),
        patch.object(
            ex,
            "_send_ascii_command",
            side_effect=lambda c: SEYD_REPLY if c == "getElevationMask" else None,
        ),
    ):
        health = ex.extract_health_data(port_status={})
    mask = health["metrics"]["elevation_mask"]
    assert mask["tracking_deg"] == 0.0 and mask["pvt_deg"] == 10.0
    # A setting, not a health signal: it must never move the overall status.
    assert "status" not in mask


def _trimble(receiver_type: str) -> TrimbleHTTPExtractor:
    return TrimbleHTTPExtractor("192.0.2.1", "ALFD", receiver_type=receiver_type)


def _extract(ex: TrimbleHTTPExtractor, mask_reply: str) -> dict:
    replies = {"elevation_mask": mask_reply}
    with (
        patch.object(ex, "_fetch_endpoint", side_effect=replies.get),
        patch.object(
            ex,
            "_test_connection",
            return_value={"status": "ok", "port": 8060, "accessible": True},
        ),
        patch.object(ex, "_check_port_status", return_value={}),
        patch.object(ex, "_fetch_merge_xml", return_value=None),
        patch.object(ex, "_fetch_individual_xml", return_value=None),
    ):
        return ex.extract_health_data()


def test_trimble_extraction_carries_the_mask() -> None:
    health = _extract(_trimble("NetR9"), "ElevationMask mask=10\n")
    assert health["metrics"]["elevation_mask"]["tracking_deg"] == 10.0


def test_netr5_is_not_asked() -> None:
    ex = _trimble("NetR5")
    asked: List[str] = []

    def fetch(name: str):
        asked.append(name)
        return None

    with (
        patch.object(ex, "_fetch_endpoint", side_effect=fetch),
        patch.object(
            ex,
            "_test_connection",
            return_value={"status": "ok", "port": 8060, "accessible": True},
        ),
        patch.object(ex, "_check_port_status", return_value={}),
        patch.object(ex, "_fetch_merge_xml", return_value=None),
        patch.object(ex, "_fetch_individual_xml", return_value=None),
    ):
        health = ex.extract_health_data()
    assert "elevation_mask" not in asked
    assert "elevation_mask" not in health["metrics"]


# --- database --------------------------------------------------------------


class _Cursor:
    def __init__(self, calls: List[Tuple[str, Any]], fail_on: str = "") -> None:
        self.calls, self.fail_on = calls, fail_on

    def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError('column "elevation_mask_deg" does not exist')


class _Conn:
    def __init__(self, fail_on: str = "") -> None:
        self.calls: List[Tuple[str, Any]] = []
        self.fail_on = fail_on

    @contextmanager
    def cursor(self):
        yield _Cursor(self.calls, self.fail_on)

    def commit(self) -> None:
        self.calls.append(("COMMIT", None))


def _writer(fail_on: str = "") -> HealthDatabaseWriter:
    w = HealthDatabaseWriter.__new__(HealthDatabaseWriter)
    w._conn = _Conn(fail_on)
    import logging

    w.logger = logging.getLogger("test")
    return w


HEALTH = {
    "station_id": "ALFD",
    "receiver_type": "NetR9",
    "timestamp": "2026-11-30T09:00:00Z",
    "overall_status": "healthy",
    "metrics": {
        "ports": {"http": {"port": 8060, "open": True, "status": "ok"}},
        "elevation_mask": {"tracking_deg": 10.0, "pvt_deg": None},
    },
}


def _updates(calls: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
    return [(s, p) for s, p in calls if "elevation_mask_deg" in s]


def test_write_health_data_stores_the_mask_on_the_summary_row() -> None:
    w = _writer()
    with (
        patch.object(w, "_ensure_station", return_value=True),
        patch.object(w, "_update_station_identity"),
    ):
        assert w.write_health_data(dict(HEALTH)) is True
    ((sql, params),) = _updates(w._conn.calls)
    assert sql.startswith("UPDATE block_health_summary")
    assert params[0] == 10.0 and params[1] == "ALFD"


def test_missing_column_loses_only_the_mask() -> None:
    """Code deployed before migration 081: the summary row must still land."""
    w = _writer(fail_on="elevation_mask_deg")
    with (
        patch.object(w, "_ensure_station", return_value=True),
        patch.object(w, "_update_station_identity"),
    ):
        assert w.write_health_data(dict(HEALTH)) is True
    sqls = [s for s, _ in w._conn.calls]
    assert any("INSERT INTO block_health_summary" in s for s in sqls)
    assert "ROLLBACK TO SAVEPOINT elevation_mask" in sqls
    assert sqls[-1] == "COMMIT"


def test_no_mask_writes_nothing() -> None:
    w = _writer()
    h = dict(HEALTH, metrics={"ports": HEALTH["metrics"]["ports"]})
    with (
        patch.object(w, "_ensure_station", return_value=True),
        patch.object(w, "_update_station_identity"),
    ):
        w.write_health_data(h)
    assert not _updates(w._conn.calls)
