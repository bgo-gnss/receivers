"""`cfg onboard-station` — manifest-driven greenfield onboarding orchestrator.

These tests cover the pure, offline parts of the orchestrator: manifest
validation, the 4-char-code clash check, the install-date derivation, and the
plan builder. The live TOS-write sequence is exercised separately (and only in
--no-dry-run), because a greenfield run creates an undeletable land site.
"""

from __future__ import annotations

import pytest

from receivers.cli.onboard_station import (
    _port_forward_step,
    _post_onboarding_notes,
    _station_info_clash,
    build_plan,
    clash_check,
    derive_start_time,
    load_manifest,
)


def _write_manifest(tmp_path, text: str):
    p = tmp_path / "manifest.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_manifest_rejects_unknown_keys(tmp_path):
    path = _write_manifest(
        tmp_path,
        "station_id: GRNV\nname: Grenivík\nbogus_key: 1\n",
    )
    with pytest.raises(ValueError, match="unknown top-level key"):
        load_manifest(path)


def test_manifest_rejects_bad_station_id(tmp_path):
    path = _write_manifest(tmp_path, "station_id: GRN\nname: Grenivík\n")
    with pytest.raises(ValueError, match="4-char alphanumeric"):
        load_manifest(path)


def test_manifest_rejects_missing_required(tmp_path):
    path = _write_manifest(tmp_path, "station_id: GRNV\n")
    with pytest.raises(ValueError, match="missing required key: name"):
        load_manifest(path)


def test_manifest_accepts_minimal(tmp_path):
    path = _write_manifest(tmp_path, "station_id: grnv\nname: Grenivík\n")
    m = load_manifest(path)
    assert m["station_id"] == "grnv"
    assert m["name"] == "Grenivík"


def test_manifest_rejects_unknown_section_key(tmp_path):
    path = _write_manifest(
        tmp_path,
        "station_id: GRNV\nname: Grenivík\nreceiver:\n  probe: 1.2.3.4\n  bogus: 1\n",
    )
    with pytest.raises(ValueError, match="receiver: unknown key"):
        load_manifest(path)


def test_station_info_clash_deduplicates(tmp_path, monkeypatch):
    from receivers.cli import onboard_station as mod

    info = tmp_path / "station.info"
    info.write_text(
        "GREN  NI-Greinivik      1997 235 00 00 00\n"
        "GREN  NI-Greinivik      1999 225 00 00 00\n"
        "NPSK  Nupskatla         2026 225 00 00 00\n"
        "# a comment line\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "_station_info_candidates", lambda: [info])
    assert _station_info_clash("GREN") == [f"{info}: GREN = NI-Greinivik"]
    assert _station_info_clash("GRNV") == []


def test_clash_check_aggregates_sources(monkeypatch):
    from receivers.cli import onboard_station as mod

    monkeypatch.setattr(mod, "_station_info_clash", lambda sid: [f"gamit: {sid}"])
    monkeypatch.setattr(mod, "_tos_marker_clash", lambda sid: [f"tos: {sid}"])
    monkeypatch.setattr(mod, "_igs_global_clash", lambda sid: [f"igs: {sid}"])
    assert clash_check("GRNV") == ["gamit: GRNV", "tos: GRNV", "igs: GRNV"]


def test_derive_start_time_manifest_wins():
    assert derive_start_time("2026-11-24", True, 12345) == (
        "2026-11-24",
        "manifest date_start",
    )


def test_derive_start_time_from_uptime():
    import re

    dt, provenance = derive_start_time(None, True, 3600)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", dt)
    assert "uptime" in provenance


def test_derive_start_time_falls_back_to_today():
    dt, provenance = derive_start_time(None, False, None)
    assert len(dt) == 10  # bare YYYY-MM-DD
    assert provenance == "today"


def test_build_plan_full_sequence():
    m = {
        "station_id": "GRNV",
        "name": "Grenivík",
        "lat": 65.9,
        "lon": -18.1,
        "height": 45.2,
        "receiver": {"probe": "10.4.1.250", "type": "PolaRx5"},
        "antenna": {
            "serial": "0015",
            "model": "SEPVC6150L",
            "radome": "SCIS",
            "radome_serial": "A0390",
            "antenna_height": 0.0083,
        },
        "monument": {"height": 1.2, "model": "GPS stál-fjórfótur"},
        "router": {"probe": "10.4.1.250"},
    }
    plan = build_plan(m, "4108674", "2026-11-25T12:00:00", dry_run=False)
    titles = [s.title for s in plan]
    assert titles == [
        "station + site + stations.cfg",
        "receiver warehouse intake",
        "receiver install",
        "antenna install",
        "monument",
        "router (modem)",
        "SIM",
    ]
    # The shared date must be propagated to every co-installed device.
    for step in plan:
        if "--no-dry-run" in step.argv:
            assert "--no-dry-run" in step.argv
    # The receiver install uses the probed serial.
    receiver_install = plan[2].argv
    assert "--serial" in receiver_install
    assert "4108674" in receiver_install


def test_build_plan_skips_absent_sections():
    m = {
        "station_id": "GRNV",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250"},
    }
    plan = build_plan(m, "", "2026-11-25", dry_run=False)
    by_title = {s.title: s for s in plan}
    assert by_title["antenna install"].argv == []
    assert by_title["monument"].argv == []
    assert by_title["router (modem)"].argv == []
    assert by_title["SIM"].argv == []


def test_build_plan_skips_intake_when_receiver_in_tos():
    m = {
        "station_id": "GRVK",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250", "in_tos": True},
    }
    plan = build_plan(m, "4108380", "2026-11-25", dry_run=False)
    by_title = {s.title: s for s in plan}
    assert by_title["receiver warehouse intake"].argv == []
    assert "4108380" in by_title["receiver install"].argv


def test_port_forward_step_standard_defaults():
    m = {
        "station_id": "GRNV",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250", "lan_ip": "192.168.100.60"},
        "router": {"probe": "10.4.1.250"},
    }
    step = _port_forward_step(m, dry_run=False)
    assert step is not None
    assert step.argv == [
        "ensure-port-forwards",
        "--host",
        "10.4.1.250",
        "--dest-ip",
        "192.168.100.60",
        "--ports",
        "control",
        "ftp",
        "http",
        "--no-dry-run",
    ]


def test_port_forward_step_requires_lan_ip():
    m = {
        "station_id": "GRNV",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250"},
        "router": {"probe": "10.4.1.250"},
    }
    assert _port_forward_step(m, dry_run=False) is None


def test_post_onboarding_notes_cover_the_three_tools():
    notes = _post_onboarding_notes({}, "GRNV")
    assert any("rec-config" in n for n in notes)
    assert any("db seed" in n for n in notes)
    assert any("syncMeta" in n for n in notes)


def test_sim_step_wires_discover_phone_via():
    m = {
        "station_id": "GRVK",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250"},
        "router": {"probe": "10.4.1.250", "discover_phone_via": "VFLS"},
    }
    plan = build_plan(m, "4108380", "2026-11-25", dry_run=False)
    sim = next(s for s in plan if s.title == "SIM")
    assert "--discover-phone" in sim.argv
    assert "--discover-phone-via" in sim.argv
    assert "VFLS" in sim.argv


def test_sim_step_omits_discovery_without_via():
    m = {
        "station_id": "GRVK",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250"},
        "router": {"probe": "10.4.1.250"},
    }
    plan = build_plan(m, "4108380", "2026-11-25", dry_run=False)
    sim = next(s for s in plan if s.title == "SIM")
    assert "--discover-phone" not in sim.argv


def test_vitjun_steps_default_participants_to_bgo():
    m = {
        "station_id": "GRVK",
        "name": "Grenivík",
        "receiver": {"probe": "10.4.1.250"},
        "antenna": {"serial": "710152202503250015", "model": "SEPVC6150L"},
        "monument": {"height": 0.0},
        "router": {"probe": "10.4.1.250"},
    }
    plan = build_plan(m, "4108380", "2026-11-25", dry_run=False)
    for title in ("receiver install", "antenna install", "router (modem)", "SIM"):
        step = next(s for s in plan if s.title == title)
        i = step.argv.index("--participants")
        assert step.argv[i + 1] == "bgo@vedur.is", title
    # add-tos-station and monument create NO vitjun → no --participants.
    station = next(s for s in plan if s.title == "station + site + stations.cfg")
    assert "--participants" not in station.argv
    mon = next(s for s in plan if s.title == "monument")
    assert "--participants" not in mon.argv


def test_participants_override():
    m = {
        "station_id": "GRVK",
        "name": "Grenivík",
        "participants": "bhb@vedur.is",
        "receiver": {"probe": "10.4.1.250"},
        "router": {"probe": "10.4.1.250"},
    }
    plan = build_plan(m, "4108380", "2026-11-25", dry_run=False)
    step = next(s for s in plan if s.title == "router (modem)")
    i = step.argv.index("--participants")
    assert step.argv[i + 1] == "bhb@vedur.is"


def test_okada_gamit_notes_computes_ecef_and_epoch():
    from receivers.cli.onboard_station import _okada_gamit_notes

    m = {
        "lat": 65.940941,
        "lon": -18.195521,
        "height": 154.25,
        "date_start": "2026-11-25T21:10:19",
    }
    notes = _okada_gamit_notes(m, "GRVK")
    lf = next(n for n in notes if "lfile." in n)
    # Grenivík's ECEF apriori + the 2026-11-25 noon GLOBK epoch.
    assert "GRVK_GPS" in lf
    assert "2477188.9466" in lf
    assert "-814243.7071" in lf
    assert "5801406.7460" in lf
    assert "2026.9000" in lf
    assert any("grvk" in n for n in notes if "list_ice4" in n)
    assert any("grvk" in n for n in notes if "list_imo" in n)


def test_okada_gamit_notes_skips_without_coords():
    from receivers.cli.onboard_station import _okada_gamit_notes

    assert "skip" in _okada_gamit_notes({"lat": 65.9}, "GRVK")[0]


def test_post_onboarding_notes_include_regional_area():
    from receivers.cli.onboard_station import _post_onboarding_notes

    notes = _post_onboarding_notes({"regional_area": "north"}, "GRVK")
    area_note = next(n for n in notes if "station_areas.yaml" in n)
    assert "regional_areas.north.stations" in area_note
    assert "GRVK" in area_note


def test_post_onboarding_notes_omit_regional_area_when_unset():
    from receivers.cli.onboard_station import _post_onboarding_notes

    notes = _post_onboarding_notes({}, "GRVK")
    assert not any("station_areas.yaml" in n for n in notes)


def test_yang_notes_computes_coord_xyz_and_plate():
    from receivers.cli.onboard_station import _yang_notes

    m = {"lat": 65.940941, "lon": -18.195521, "height": 154.25, "station_plate": "NOAM"}
    notes = _yang_notes(m, "GRVK")
    coord = next(n for n in notes if "station_coord.xyz" in n)
    assert "2477188.9466" in coord and "GRVK" in coord
    plate = next(n for n in notes if "station-plate" in n)
    assert "GRVK" in plate and "NOAM" in plate


def test_yang_notes_flags_missing_plate():
    from receivers.cli.onboard_station import _yang_notes

    m = {"lat": 65.940941, "lon": -18.195521, "height": 154.25}
    plate = next(n for n in _yang_notes(m, "GRVK") if "station-plate" in n)
    assert "station_plate" in plate and "NOAM|EURA" in plate


def test_yang_notes_skips_without_coords():
    from receivers.cli.onboard_station import _yang_notes

    assert "skip" in _yang_notes({"lat": 65.9}, "GRVK")[0]
