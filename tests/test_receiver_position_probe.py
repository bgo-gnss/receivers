"""Receiver position probe — an empty static slot is not a position.

SVHC (2026-12-10): a PolaRx5 in ``PVTMode, Static, …, auto`` answers
``getStaticPosGeodetic`` with 0/0/0. The onboarding took that as the station's
position and planned to register it at 0°N 0°E. The live PVTGeodetic2 fix is
the fallback; an all-zero static reply must never be returned as a position.
"""

from __future__ import annotations

import math
import struct

import pytest

from receivers.cfg import probe
from receivers.cfg.probe import (
    parse_pvt_geodetic2,
    parse_static_pos_geodetic,
    read_receiver_position,
)

ZERO_STATIC = "$R: getStaticPosGeodetic\n  StaticPosGeodetic, Geodetic1, 0.000000000, 0.000000000, 0.0000, WGS84\n"
REAL_STATIC = (
    "  StaticPosGeodetic, Geodetic1, 64.009313000, -16.816560000, 727.4100, WGS84\n"
)
SVHC = (63.99896505, -16.84019192, 564.808)


def _pvt_block(lat=SVHC[0], lon=SVHC[1], h=SVHC[2], mode=3, error=0) -> bytes:
    """A PVTGeodetic2 block as the receiver sends it (header + body)."""
    head = b"$@" + b"\x00\x00" + struct.pack("<HH", 4007, 96)
    body = struct.pack("<IH", 0, 2448) + bytes([mode, error])
    body += struct.pack("<ddd", math.radians(lat), math.radians(lon), h)
    return (head + body).ljust(96, b"\x00")


def test_static_all_zero_is_no_position():
    assert parse_static_pos_geodetic(ZERO_STATIC) is None


def test_static_real_position_is_returned():
    assert parse_static_pos_geodetic(REAL_STATIC) == (64.009313, -16.81656, 727.41)


def test_pvt_fixed_mode_is_accepted():
    lat, lon, h = parse_pvt_geodetic2(_pvt_block())
    assert lat == pytest.approx(SVHC[0]) and lon == pytest.approx(SVHC[1])
    assert h == pytest.approx(SVHC[2])


@pytest.mark.parametrize(
    "block",
    [
        _pvt_block(mode=0),  # no PVT
        _pvt_block(error=1),  # PVT error
        _pvt_block(h=-2e10),  # do-not-use
        b"",
        None,
    ],
)
def test_pvt_without_a_solution_is_no_position(block):
    assert parse_pvt_geodetic2(block) is None


class FakeClient:
    def __init__(self, static: str, pvt: bytes):
        self.static, self.pvt = static, pvt

    def send_command(self, cmd, wait_time=0.0):
        assert cmd == "getStaticPosGeodetic"
        return self.static

    def request_sbf_block(self, name, block_id):
        assert block_id == 4007
        return self.pvt


def test_empty_static_falls_through_to_the_pvt_fix():
    pos = read_receiver_position(FakeClient(ZERO_STATIC, _pvt_block()))
    assert pos is not None and pos[3] == "pvt"
    assert pos[0] == pytest.approx(SVHC[0])


def test_set_static_position_wins():
    pos = read_receiver_position(FakeClient(REAL_STATIC, _pvt_block()))
    assert pos == (64.009313, -16.81656, 727.41, "static")


def test_no_static_and_no_fix_is_none():
    assert read_receiver_position(FakeClient(ZERO_STATIC, _pvt_block(mode=0))) is None


def test_add_tos_station_probe_fallback_never_returns_zero(monkeypatch):
    """The CALL SITE: cfg/probe.py's identity fallback (add-tos-station, cfg
    extract) used its own static-only parser and wrote 0/0/0 too."""
    from receivers.cfg import device_probe
    from receivers.config import receivers_config
    from receivers.septentrio import tcp_client

    class Client(FakeClient):
        def __init__(self, *a, **k):
            super().__init__(ZERO_STATIC, _pvt_block())

        def connect(self):
            return True

        def disconnect(self):
            pass

    class Cfg:
        def get_receiver_config(self, _):
            return {}

    monkeypatch.setattr(tcp_client, "PolaRX5TCPClient", Client)
    monkeypatch.setattr(receivers_config, "get_receivers_config", lambda: Cfg())
    monkeypatch.setattr(device_probe, "probe_receiver", lambda *a, **k: None)
    ident = probe._fallback_identity_from_lightweight_probe(
        "SVHC", {"router": {"ip": "10.6.2.12"}}
    )
    assert ident["latitude"] == pytest.approx(SVHC[0])
    assert ident["height"] == pytest.approx(SVHC[2])
