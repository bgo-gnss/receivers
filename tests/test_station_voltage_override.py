"""Station-specific voltage thresholds (stations.cfg voltage_thresholds).

SVIN's receiver sits ~1.38 V below its battery: a 200 m cable plus a Campbell CR6
in the feed. These tests pin the parse, the threshold merge, and every place
that judges or stores a voltage. Each one has its own copy of the wiring:
the TCP, RxTools, Trimble and G10 extractors, live_health, db_writer and the
Icinga client.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from receivers.health.metrics import HealthStatus, load_thresholds
from receivers.health.voltage_override import (
    StationVoltageOverride,
    annotate_power_metric,
    parse_voltage_override,
    safe_parse_voltage_override,
)

SVIN_CFG = {
    "station_id": "SVIN",
    "power_type": "battery",
    "voltage_thresholds": "10.2, 10.6, 13.6, 14.6",
    "voltage_offset": "1.38",
    "voltage_basis": "cable-corrected; field 2026-12-10 (vitjun 6022) + CR6",
}
SVIN = StationVoltageOverride(10.2, 10.6, 13.6, 14.6, offset=1.38, basis="b")

GET_CFG = "receivers.config_utils.get_station_config"


# ---------------------------------------------------------------- parse


def test_parse_svin_block():
    ov = parse_voltage_override(SVIN_CFG)
    assert (ov.critical_low, ov.warning_low, ov.warning_high, ov.critical_high) == (
        10.2,
        10.6,
        13.6,
        14.6,
    )
    assert ov.offset == pytest.approx(1.38)
    assert "vitjun 6022" in ov.basis
    assert ov.battery_equivalent(11.21) == pytest.approx(12.59)


@pytest.mark.parametrize(
    "cfg", [None, {}, {"power_type": "battery"}, {"voltage_thresholds": " "}]
)
def test_no_override_when_absent(cfg):
    assert parse_voltage_override(cfg) is None


def test_offset_defaults_to_zero():
    ov = parse_voltage_override({"voltage_thresholds": "10,11,14,15"})
    assert ov.offset == 0.0 and ov.basis == ""


@pytest.mark.parametrize(
    "raw",
    ["10.2, 10.6, 13.6", "10.6, 10.2, 13.6, 14.6", "10.2, x, 13.6, 14.6", "1,1,2,3"],
)
def test_malformed_raises_and_safe_parse_logs(raw, caplog):
    cfg = {"voltage_thresholds": raw}
    with pytest.raises(ValueError):
        parse_voltage_override(cfg)
    with caplog.at_level(logging.ERROR):
        assert safe_parse_voltage_override(cfg, "SVIN") is None
    assert "invalid voltage override" in caplog.text


def test_bad_offset_raises():
    with pytest.raises(ValueError):
        parse_voltage_override(
            {"voltage_thresholds": "10,11,14,15", "voltage_offset": "a"}
        )


# ---------------------------------------------------------- thresholds


def test_load_thresholds_override_wins_over_power_type():
    base = load_thresholds(power_type="dcdc")
    cfg = load_thresholds(power_type="dcdc", voltage_override=SVIN)
    assert (
        cfg.voltage_critical_low,
        cfg.voltage_warning_low,
        cfg.voltage_warning_high,
        cfg.voltage_critical_high,
    ) == (10.2, 10.6, 13.6, 14.6)
    assert base.voltage_warning_low != 10.6
    # Non-voltage thresholds untouched.
    assert cfg.temp_critical_high == base.temp_critical_high


# ---------------------------------------------------------- extractors


def _bands(checker):
    return [checker.check_voltage(v).status for v in (11.21, 10.6, 10.2, 13.6, 14.6)]


SVIN_BANDS = [
    HealthStatus.OK,
    HealthStatus.WARNING,
    HealthStatus.CRITICAL,
    HealthStatus.WARNING,
    HealthStatus.CRITICAL,
]


def test_polarx5_tcp_extractor_uses_station_override():
    from receivers.health.polarx5_tcp_extractor import PolaRX5TCPExtractor

    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        ex = PolaRX5TCPExtractor("10.4.2.22", "SVIN")
    assert ex.voltage_override is not None
    assert _bands(ex.metric_checker) == SVIN_BANDS


def test_polarx5_tcp_extractor_without_override_keeps_fleet_limits():
    from receivers.health.polarx5_tcp_extractor import PolaRX5TCPExtractor

    with patch(GET_CFG, return_value={"power_type": "battery"}):
        ex = PolaRX5TCPExtractor("10.4.2.22", "XXXX")
    assert ex.metric_checker.check_voltage(11.21).status != HealthStatus.OK


def test_rxtools_extractor_loads_station_config_when_none_given():
    from receivers.health.rxtools_extractor import RxToolsExtractor

    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        ex = RxToolsExtractor(station_id="SVIN")
    assert _bands(ex._checker) == SVIN_BANDS


def test_trimble_extractor_uses_station_override():
    from receivers.health.trimble_http_extractor import TrimbleHTTPExtractor

    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        ex = TrimbleHTTPExtractor("10.0.0.1", "SVIN")
    assert _bands(ex.metric_checker) == SVIN_BANDS


def test_g10_extractor_uses_station_override():
    from receivers.health.g10_http_extractor import G10HTTPExtractor

    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        ex = G10HTTPExtractor("10.0.0.1", "SVIN")
    assert _bands(ex.metric_checker) == SVIN_BANDS


# ---------------------------------------------------------- live health


def _fake_receiver(voltage, status="ok"):
    rx = MagicMock()
    rx.get_health_status.return_value = {
        "station_id": "SVIN",
        "overall_status": "healthy",
        "metrics": {"power": {"voltage": voltage, "status": status}},
    }
    return rx


def test_live_health_annotates_power_metric():
    from receivers.health.live_health import gather_comprehensive_health

    h = gather_comprehensive_health(
        "SVIN",
        dict(SVIN_CFG),
        _fake_receiver(11.21),
        include_files=False,
        include_ntrip=False,
    )
    power = h["metrics"]["power"]
    assert power["thresholds_source"] == "station"
    assert power["battery_equiv_voltage"] == pytest.approx(12.59)
    assert power["voltage_offset"] == pytest.approx(1.38)
    assert "vitjun 6022" in power["voltage_basis"]
    assert power["thresholds"]["warning_low"] == 10.6


def test_live_health_without_override_adds_nothing():
    from receivers.health.live_health import gather_comprehensive_health

    h = gather_comprehensive_health(
        "XXXX",
        {"power_type": "battery"},
        _fake_receiver(12.5),
        include_files=False,
        include_ntrip=False,
    )
    assert "thresholds_source" not in h["metrics"]["power"]


def test_mains_blanket_ok_yields_to_station_override():
    from receivers.health.live_health import gather_comprehensive_health

    cfg = dict(SVIN_CFG, power_type="mains")
    h = gather_comprehensive_health(
        "SVIN",
        cfg,
        _fake_receiver(9.9, "critical"),
        include_files=False,
        include_ntrip=False,
    )
    assert h["metrics"]["power"]["status"] == "critical"


def test_annotate_is_noop_without_power_metric():
    health = {"metrics": {}}
    annotate_power_metric(health, SVIN)
    assert health == {"metrics": {}}


# ---------------------------------------------------------- db writer


def _writer():
    from receivers.health.db_writer import HealthDatabaseWriter

    w = HealthDatabaseWriter.__new__(HealthDatabaseWriter)
    w._conn = MagicMock()
    w._station_cache = set()
    w.logger = logging.getLogger("test.dbwriter")
    cur = w._conn.cursor.return_value.__enter__.return_value
    return w, cur


def _override_updates(cur):
    return [c for c in cur.execute.call_args_list if "voltage_warning_low" in c.args[0]]


def test_db_writer_syncs_override_columns():
    w, cur = _writer()
    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        assert w._ensure_station("SVIN", "PolaRX5")
    (call,) = _override_updates(cur)
    assert call.args[1][:5] == (10.2, 10.6, 13.6, 14.6, pytest.approx(1.38))
    assert call.args[1][-1] == "SVIN"


def test_db_writer_clears_columns_when_override_removed():
    w, cur = _writer()
    with patch(GET_CFG, return_value={"power_type": "battery"}):
        assert w._ensure_station("SVIN", "PolaRX5")
    (call,) = _override_updates(cur)
    assert call.args[1] == (None, None, None, None, None, None, "SVIN")


def test_db_writer_keeps_columns_when_config_fails_to_load():
    w, cur = _writer()
    with patch(GET_CFG, side_effect=RuntimeError("cfg unreadable")):
        assert w._ensure_station("SVIN", "PolaRX5")
    assert _override_updates(cur) == []


def test_db_writer_missing_columns_never_blocks_station_write():
    w, cur = _writer()

    def execute(sql, params=None):
        if "voltage_warning_low" in sql:
            raise RuntimeError('column "voltage_warning_low" does not exist')

    cur.execute.side_effect = execute
    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        assert w._ensure_station("SVIN", "PolaRX5") is True
    assert w._voltage_override_unsupported is True
    # Second station: no further attempt.
    cur.execute.reset_mock()
    with patch(GET_CFG, return_value=dict(SVIN_CFG)):
        assert w._ensure_station("SVIE", "PolaRX5") is True
    assert _override_updates(cur) == []


# ---------------------------------------------------------- icinga


def test_icinga_voltage_check_uses_station_limits():
    from receivers.monitoring.icinga_client import IcingaClient

    client = IcingaClient.__new__(IcingaClient)
    from receivers.health.metrics import MetricChecker, ThresholdConfig

    client.metric_checker = MetricChecker(ThresholdConfig())
    with patch(
        "receivers.health.voltage_override.load_station_voltage_override",
        return_value=SVIN,
    ):
        checker = client._voltage_checker_for("SVIN")
    assert checker.check_voltage(11.21).status == HealthStatus.OK
    with patch(
        "receivers.health.voltage_override.load_station_voltage_override",
        return_value=None,
    ):
        assert client._voltage_checker_for("XXXX") is client.metric_checker


def test_icinga_send_voltage_check_goes_through_station_limits():
    from receivers.health.metrics import MetricChecker, ThresholdConfig
    from receivers.monitoring.icinga_client import IcingaClient

    client = IcingaClient.__new__(IcingaClient)
    client.metric_checker = MetricChecker(ThresholdConfig())
    sent = {}
    client._send_metric_check = lambda station, name, result: sent.update(r=result)
    with patch(
        "receivers.health.voltage_override.load_station_voltage_override",
        return_value=SVIN,
    ):
        client.send_voltage_check("SVIN", 11.21)
    assert sent["r"].status == HealthStatus.OK
