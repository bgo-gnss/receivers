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


FULL_MANIFEST = {
    "station_id": "GRNV",
    "name": "Grenivík",
    "lat": 65.9,
    "lon": -18.1,
    "height": 45.2,
    "station_plate": "NOAM",
    "geology": {
        "characteristic": "bedrock",
        "bedrock_type": "igneous",
        "bedrock_condition": "jointed",
        "near_fault_zones": "false",
    },
    "receiver": {"probe": "10.4.1.250", "type": "PolaRx5"},
    "antenna": {
        "serial": "0015",
        "model": "SEPVC6150L",
        "radome": "SCIS",
        "radome_serial": "A0390",
        "antenna_height": 0.0083,
        "azimuth": 2.5,
        "reference_point": "BPA",
    },
    "monument": {
        "height": 1.2,
        "model": "GPS stál-fjórfótur",
        "foundation_depth": 1.5,
        "inscription": "IMO GRNV",
    },
    "router": {"probe": "10.4.1.250"},
}
START = "2026-11-25T12:00:00"


def _full_plan(dry_run: bool = False):
    import copy

    return build_plan(copy.deepcopy(FULL_MANIFEST), "4108674", START, dry_run)


def _flag(argv, flag):
    return argv[argv.index(flag) + 1]


def test_build_plan_full_sequence():
    plan = _full_plan()
    assert [s.title for s in plan] == [
        "station + site + stations.cfg",
        "receiver warehouse intake",
        "receiver install",
        "antenna install",
        "radome install (site log §4)",
        "monument",
        "router (modem)",
        "SIM",
        "tectonic plate (site log §2)",
        "antenna reference point (site log §4)",
        "monument foundation depth (site log §1)",
        "monument inscription (site log §1)",
    ]
    # Every write-capable step commits in apply mode.
    for step in plan:
        assert "--no-dry-run" in step.argv, step.title
    # The receiver install uses the probed serial.
    assert _flag(plan[2].argv, "--serial") == "4108674"


def test_attribute_writes_come_after_every_device_join():
    """A refused attribute write must not strand un-joined devices (no resume)."""
    plan = [s for s in _full_plan() if s.argv]
    joins = [
        i
        for i, s in enumerate(plan)
        if s.argv[0]
        in ("add-tos-station", "add-receiver", "move-device", "add-monument")
        or s.argv[0].startswith("replace-")
    ]
    attr = [
        i for i, s in enumerate(plan) if s.runner == "tos" or s.argv[0] == "set-attr"
    ]
    assert attr and max(joins) < min(attr)


def test_build_plan_shares_one_install_instant():
    """Every co-installed device is dated from the same instant (no session split)."""
    dated = 0
    for step in _full_plan():
        for flag in ("--date", "--date-start"):
            if flag in step.argv:
                assert _flag(step.argv, flag) == START, step.title
                dated += 1
    # station, intake, receiver, antenna, radome, monument, modem, SIM
    assert dated == 8


def test_antenna_step_never_infers_the_radome():
    by_title = {s.title: s for s in _full_plan()}
    assert "--no-radome" in by_title["antenna install"].argv
    assert _flag(by_title["antenna install"].argv, "--azimuth") == "2.5"


def test_radome_installed_explicitly_by_serial():
    argv = {s.title: s for s in _full_plan()}["radome install (site log §4)"].argv
    assert argv[:3] == ["move-device", "--subtype", "radome"]
    assert _flag(argv, "--serial") == "A0390"
    assert _flag(argv, "--to") == "GRNV"


def test_radome_none_gets_no_radome_step_but_still_no_radome_flag():
    import copy

    m = copy.deepcopy(FULL_MANIFEST)
    m["antenna"]["radome"] = "NONE"
    del m["antenna"]["radome_serial"]
    by_title = {s.title: s for s in build_plan(m, "1", START, False)}
    assert by_title["radome install (site log §4)"].argv == []
    assert "--no-radome" in by_title["antenna install"].argv


def test_tectonic_plate_goes_through_tos_with_the_renderer_spelling():
    step = {s.title: s for s in _full_plan()}["tectonic plate (site log §2)"]
    assert step.runner == "tos"
    # Undated: tos station set dates it from the station's date_start.
    assert step.argv == [
        "set",
        "GRNV",
        "tectonic_plate",
        "North America",
        "--no-dry-run",
    ]


def test_geology_forwarded_to_add_tos_station():
    argv = _full_plan()[0].argv
    assert _flag(argv, "--geological-characteristic") == "bedrock"
    assert _flag(argv, "--bedrock-type") == "igneous"
    assert _flag(argv, "--bedrock-condition") == "jointed"
    assert _flag(argv, "--is-near-fault-zones") == "false"


def test_device_attribute_steps_carry_no_intent_and_no_date():
    """A first-time add needs no --change/--correct; set-attr dates from the install."""
    for step in _full_plan():
        if step.argv[:1] == ["set-attr"]:
            assert "--change" not in step.argv and "--correct" not in step.argv
            assert "--date" not in step.argv
    by_title = {s.title: s for s in _full_plan()}
    fd = by_title["monument foundation depth (site log §1)"].argv
    assert (_flag(fd, "--subtype"), _flag(fd, "--field"), _flag(fd, "--value")) == (
        "monument",
        "foundation_depth",
        "1.5",
    )


def test_every_step_parses_through_the_real_parser():
    """Guards against building a flag a verb does not have (fails only in apply)."""
    import argparse

    from tostools.tos import _add_station_set_parser

    from receivers.cli.onboard_station import _build_cfg_parser

    cfg_parser = _build_cfg_parser()
    tos_root = argparse.ArgumentParser()
    _add_station_set_parser(tos_root.add_subparsers())
    seen = set()
    for step in _full_plan():
        if not step.argv:
            continue
        seen.add(step.runner)
        if step.runner == "cfg":
            cfg_parser.parse_args(["cfg"] + step.argv)
        else:
            tos_root.parse_args(step.argv)
    assert seen == {"cfg", "tos"}


@pytest.mark.parametrize(
    "given, stored",
    [
        (True, "true"),
        (False, "false"),
        ("yes", "true"),
        ("nei", "false"),
        ("já", "true"),
    ],
)
def test_near_fault_zones_normalised_to_tos_boolean(tmp_path, given, stored):
    import yaml

    text = yaml.safe_dump(
        {
            "station_id": "GRNV",
            "name": "Grenivík",
            "geology": {"near_fault_zones": given},
        },
        allow_unicode=True,
    )
    m = load_manifest(_write_manifest(tmp_path, text))
    assert m["geology"]["near_fault_zones"] == stored


# ---------------------------------------------------------------------------
# Manifest typing + site-log validation
# ---------------------------------------------------------------------------

BASE_YAML = "station_id: GRNV\nname: Grenivík\n"


@pytest.mark.parametrize(
    "extra, match",
    [
        ("antenna:\n  serial: 0015\n", "antenna.serial must be a quoted string"),
        ("lat: 65.9\nlon: -18.1\n", "lat/lon/height go together"),
        (
            'antenna:\n  serial: "0015"\n  radome: SCIS\n',
            "radome_serial is missing",
        ),
        ('antenna:\n  serial: ""\n', "M3G refuses"),
        ("station_plate: PAC\n", "station_plate must be one of"),
        ("geology:\n  bedrock_type: basalt\n", "geology.bedrock_type must be"),
        ("geology:\n  near_fault_zones: maybe\n", "near_fault_zones must be"),
        ("monument:\n  height: 1.2\n", "monument.model is required"),
        ("monument:\n  height: 1.2\n  model: tripod\n", "no site-log mapping"),
        ("date_start: 24/11/2026\n", "date_start must be"),
        ("monument:\n  height: yes\n", "monument.height must be a number"),
    ],
)
def test_manifest_refuses_site_log_hazards(tmp_path, extra, match):
    path = _write_manifest(tmp_path, BASE_YAML + extra)
    with pytest.raises(ValueError, match=match):
        load_manifest(path)


def test_manifest_coerces_lossless_yaml_types(tmp_path):
    path = _write_manifest(
        tmp_path,
        BASE_YAML
        + "date_start: 2026-11-24\n"
        + "station_plate: eura\n"
        + "geology:\n  near_fault_zones: no\n"
        + "lat: 0\nlon: -18\nheight: 45\n",
    )
    m = load_manifest(path)
    assert m["date_start"] == "2026-11-24"
    assert m["station_plate"] == "EURA"
    # TOS boolean spelling (YAML `no` → False → "false").
    assert m["geology"]["near_fault_zones"] == "false"
    assert m["lat"] == 0.0  # a zero coordinate is a coordinate


def test_manifest_example_is_valid(tmp_path):
    from receivers.cli.onboard_station import MANIFEST_EXAMPLE

    load_manifest(_write_manifest(tmp_path, MANIFEST_EXAMPLE))


# ---------------------------------------------------------------------------
# Orchestrator (apply/dry-run wiring, with every external call stubbed)
# ---------------------------------------------------------------------------


@pytest.fixture
def orchestrated(tmp_path, monkeypatch):
    """Stub probes, clash check and both runners; record executed steps."""
    import argparse
    import types

    import yaml

    from receivers.cli import onboard_station as mod

    manifest = dict(FULL_MANIFEST)
    manifest["date_start"] = START
    path = tmp_path / "m.yaml"
    path.write_text(yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8")

    calls: list = []
    state = {"clashes": [], "fail_at": None}

    def run(kind):
        def _run(*a):
            argv = a[-1]
            calls.append((kind, list(argv)))
            return 1 if state["fail_at"] == len(calls) else 0

        return _run

    monkeypatch.setattr(mod, "clash_check", lambda sid: state["clashes"])
    monkeypatch.setattr(
        mod,
        "_probe_identity",
        lambda *a: types.SimpleNamespace(
            serial="4108674", model_raw="POLARX5", firmware_version="5.7.0"
        ),
    )
    monkeypatch.setattr(mod, "_uptime_seconds", lambda *a: None)
    monkeypatch.setattr(mod, "_probe_position", lambda *a: None)
    monkeypatch.setattr(mod, "_run_cfg_subverb", run("cfg"))
    monkeypatch.setattr(mod, "_run_tos_station_verb", run("tos"))

    def go(*, apply: bool) -> int:
        args = argparse.Namespace(manifest=str(path), no_dry_run=apply, json=False)
        return mod.onboard_station(args)

    return types.SimpleNamespace(go=go, calls=calls, state=state)


def test_apply_runs_every_step_in_order_through_the_right_runner(orchestrated):
    assert orchestrated.go(apply=True) == 0
    expected = [(s.runner, s.argv) for s in _full_plan() if s.argv]
    assert orchestrated.calls == expected


def test_dry_run_executes_nothing(orchestrated):
    assert orchestrated.go(apply=False) == 0
    assert orchestrated.calls == []


def test_clash_executes_nothing(orchestrated):
    orchestrated.state["clashes"] = ["TOS: GRNV = Grenivík"]
    assert orchestrated.go(apply=True) == 2
    assert orchestrated.calls == []


def test_failure_stops_the_sequence_and_lists_the_rest(orchestrated, capsys):
    orchestrated.state["fail_at"] = 3  # receiver install fails
    assert orchestrated.go(apply=True) == 1
    assert len(orchestrated.calls) == 3
    err = capsys.readouterr().err
    assert "Do not re-run" in err
    assert "move-device --subtype radome" in err  # a later step, listed by hand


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
