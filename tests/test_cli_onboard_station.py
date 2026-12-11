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
        "fracture_spacing": "51-200 cm",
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
        "cable_type": "LMR400",
        "cable_length": 30.0,
    },
    "monument": {
        "height": 1.2,
        "model": "GPS stál-fjórfótur",
        "foundation_depth": 1.5,
        "inscription": "IMO GRNV",
        "marker_description": "BRASS NAIL",
    },
    "router": {"probe": "10.4.1.250"},
}
START = "2026-11-25T12:00:00"


def _full_plan(dry_run: bool = False):
    import copy

    return build_plan(
        copy.deepcopy(FULL_MANIFEST), "4108674", START, dry_run, elevation_cutoff=0.0
    )


def _flag(argv, flag):
    return argv[argv.index(flag) + 1]


def test_build_plan_full_sequence():
    plan = _full_plan()
    assert [s.title for s in plan] == [
        "station + site + stations.cfg",
        "receiver warehouse intake",
        "receiver install",
        "antenna warehouse intake",
        "antenna install",
        "radome install (site log §4)",
        "monument",
        "router (modem)",
        "SIM",
        "tectonic plate (site log §2)",
        "fracture spacing (site log §1)",
        "receiver elevation cutoff (site log §3)",
        "antenna reference point (site log §4)",
        "antenna cable type (site log §4)",
        "antenna cable length (site log §4)",
        "monument inscription (site log §1)",
        "monument marker description (site log §1)",
        "install visit",
    ]
    # Every write-capable step commits in apply mode.
    for step in plan:
        if step.argv:  # an intake TOS does not need is a skipped step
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
                # A warehouse intake is dated a minute BEFORE the install, so
                # its warehouse join is not a zero-length period.
                want = "2026-11-25T11:59:00" if "intake" in step.title else START
                assert _flag(step.argv, flag) == want, step.title
                dated += 1
    # station, intake, receiver, antenna, radome, monument, modem, SIM, visit,
    # plate, fracture spacing
    assert dated == 11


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
    # Dated EXPLICITLY at the install instant: tostools used to cut the
    # station's date_start to the day (SVHC 2026-12-10: written at 00:00).
    assert step.argv == [
        "set",
        "GRNV",
        "tectonic_plate",
        "North America",
        "--date",
        START,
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
    # foundation_depth rides add-monument now (opened with the offsets).
    assert "monument foundation depth (site log §1)" not in by_title
    assert _flag(by_title["monument"].argv, "--foundation-depth") == "1.5"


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


class FakeLookup:
    """In-memory :class:`onboard_preflight.Lookup`. Default = a clean warehouse.

    The antenna 0015 (SEPVC6150L) and radome A0390 (SCIS) from FULL_MANIFEST
    sit in warehouse 1; the probed receiver is not in TOS yet; GRNV is free.
    """

    WAREHOUSE = (1, "location", "B9 - Kjallari - Jörð")

    def __init__(self):
        self.markers: set = set()
        self.gps: dict = {}
        self.names: dict = {}
        self.devices = {
            ("antenna", "0015"): _entity(100, model="SEPVC6150L"),
            ("radome", "A0390"): _entity(101, model="SCIS"),
        }
        #: station id_entity → vitjun records (flat TOS-UI shape)
        self.visit_rows: dict = {}
        self.parents = {100: self.WAREHOUSE, 101: self.WAREHOUSE}
        #: serial → [(id_entity, subtype, stored serial)] for near()
        self.near_hits: dict = {}
        #: (station id_entity, subtype) → open child id, for open_child()
        self.open_children: dict = {}
        self.fail = False

    def near(self, serial):
        self._check()
        return list(self.near_hits.get(serial, []))

    def open_child(self, station_eid, subtype):
        self._check()
        return self.open_children.get((station_eid, subtype))

    def _check(self):
        from receivers.cli.onboard_preflight import PreflightUnavailableError

        if self.fail:
            raise PreflightUnavailableError("TOS read /entity/1/ failed: timeout")

    def marker_taken(self, sid):
        self._check()
        return sid in self.markers or sid in self.gps

    def gps_station(self, sid):
        self._check()
        return self.gps.get(sid)

    def entity_name(self, eid):
        self._check()
        return self.names.get(eid)

    def device(self, subtype, serial):
        self._check()
        return self.devices.get((subtype, serial))

    def open_parent(self, eid):
        self._check()
        return self.parents.get(eid)

    def visits(self, eid):
        self._check()
        return list(self.visit_rows.get(eid, []))

    def install(self, subtype, serial, eid, station_eid=500):
        """Put a device in TOS and join it to ``station_eid``."""
        self.devices[(subtype, serial)] = _entity(eid)
        self.parents[eid] = (station_eid, "station", "GRNV")


def _entity(eid, **attrs):
    return {
        "id_entity": eid,
        "attributes": [
            {"code": k, "value": v, "date_to": None} for k, v in attrs.items()
        ],
    }


@pytest.fixture
def orchestrated(tmp_path, monkeypatch):
    """Stub probes, clash check, TOS reads and both runners; record steps.

    The journal lands under ``tmp_path`` (XDG_CACHE_HOME), so a test sees
    exactly the journal its own runs wrote.
    """
    import argparse
    import copy
    import types

    import yaml

    from receivers.cli import onboard_station as mod

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    manifest = copy.deepcopy(FULL_MANIFEST)
    manifest["date_start"] = START
    path = tmp_path / "m.yaml"

    calls: list = []
    state = {
        "clashes": [],
        "clash_tos": [],
        "fail_at": None,
        "uptime": None,
        "cutoff": 0.0,
        "cutoff_probes": 0,
        "manifest": manifest,
    }
    look = FakeLookup()

    def run(kind):
        def _run(*a):
            argv = a[-1]
            calls.append((kind, list(argv)))
            return 1 if state["fail_at"] == len(calls) else 0

        return _run

    def clash(sid, include_tos=True):
        state["clash_tos"].append(include_tos)
        return state["clashes"]

    monkeypatch.setattr(mod, "clash_check", clash)
    monkeypatch.setattr(
        mod,
        "_probe_identity",
        lambda *a: types.SimpleNamespace(
            serial="4108674", model_raw="POLARX5", firmware_version="5.7.0"
        ),
    )
    monkeypatch.setattr(mod, "_uptime_seconds", lambda *a: state["uptime"])
    monkeypatch.setattr(mod, "_probe_position", lambda *a: None)

    def cutoff(*a):
        state["cutoff_probes"] += 1
        return state["cutoff"]

    monkeypatch.setattr(mod, "_probe_elevation_cutoff", cutoff)
    monkeypatch.setattr(mod, "_run_cfg_subverb", run("cfg"))
    monkeypatch.setattr(mod, "_run_tos_station_verb", run("tos"))
    monkeypatch.setattr(mod, "_tos_lookup", lambda: look)

    def go(*, apply: bool, resume=False, mark_done=None, skip_preflight=False):
        path.write_text(
            yaml.safe_dump(state["manifest"], allow_unicode=True), encoding="utf-8"
        )
        args = argparse.Namespace(
            manifest=str(path),
            no_dry_run=apply,
            json=False,
            resume=resume,
            mark_done=mark_done,
            skip_preflight=skip_preflight,
        )
        return mod.onboard_station(args)

    def journal():
        from receivers.cli.onboard_journal import Journal

        return Journal.load("GRNV")

    return types.SimpleNamespace(
        go=go, calls=calls, state=state, look=look, journal=journal
    )


def _keys_run(calls):
    """Journal keys of the recorded calls, via the full plan's argv."""
    from receivers.cli.onboard_journal import comparable_argv

    by_argv = {tuple(comparable_argv(s.argv)): s.key for s in _full_plan() if s.argv}
    return [by_argv[tuple(comparable_argv(argv))] for _, argv in calls]


def test_apply_runs_every_step_in_order_through_the_right_runner(orchestrated):
    assert orchestrated.go(apply=True) == 0
    expected = [(s.runner, s.argv) for s in _full_plan() if s.argv]
    assert orchestrated.calls == expected
    j = orchestrated.journal()
    assert j.complete and j.start == START and j.serial == "4108674"
    assert set(j.completed) == {s.key for s in _full_plan() if s.argv}


def test_dry_run_executes_nothing(orchestrated):
    assert orchestrated.go(apply=False) == 0
    assert orchestrated.calls == []
    assert orchestrated.journal() is None  # a dry run leaves no journal


def test_clash_executes_nothing(orchestrated):
    orchestrated.state["clashes"] = ["TOS: GRNV = Grenivík"]
    assert orchestrated.go(apply=True) == 2
    assert orchestrated.calls == []


def test_failure_stops_the_sequence_and_says_how_to_resume(orchestrated, capsys):
    orchestrated.state["fail_at"] = 3  # receiver install fails
    assert orchestrated.go(apply=True) == 1
    assert len(orchestrated.calls) == 3
    err = capsys.readouterr().err
    assert "Do not re-run" in err
    assert "--resume" in err and "--mark-done receiver-install" in err
    assert "move-device --subtype radome" in err  # a later step, listed by hand
    j = orchestrated.journal()
    assert j.failed == "receiver-install" and not j.complete
    assert set(j.completed) == {"station", "receiver-intake"}


# -- resume ------------------------------------------------------------------


def _fail_then_resume(o, fail_at=3):
    """First run dies at call ``fail_at``; TOS then holds the station."""
    o.state["fail_at"] = fail_at
    assert o.go(apply=True) == 1
    first = list(o.calls)
    o.calls.clear()
    o.state["fail_at"] = None
    o.look.gps["GRNV"] = 500
    o.look.names[500] = "Grenivík"
    # step 2 (add-receiver) put the receiver in the warehouse
    o.look.devices[("gnss_receiver", "4108674")] = _entity(300)
    o.look.parents[300] = FakeLookup.WAREHOUSE
    return first


def test_resume_runs_only_the_steps_left(orchestrated):
    first = _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True, resume=True) == 0
    full = [k for k in (s.key for s in _full_plan() if s.argv)]
    # the failed step runs again, then everything after it — nothing before
    assert _keys_run(orchestrated.calls) == full[2:]
    assert _keys_run(first) == full[:3]
    assert orchestrated.journal().complete


def test_resume_reuses_the_first_runs_install_instant(orchestrated):
    """Uptime moves on between runs; the resumed devices must not."""
    m = orchestrated.state["manifest"]
    del m["date_start"]
    m["date_from_uptime"] = True
    orchestrated.state["uptime"] = 3600
    _fail_then_resume(orchestrated)
    first_start = orchestrated.journal().start
    orchestrated.state["uptime"] = 7 * 86400  # a re-derivation would differ
    assert orchestrated.go(apply=True, resume=True) == 0
    dates = {
        argv[argv.index(f) + 1]
        for _, argv in orchestrated.calls
        for f in ("--date", "--date-start")
        if f in argv
    }
    assert dates == {first_start}


def test_resume_skips_only_the_tos_part_of_the_clash_check(orchestrated):
    _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True, resume=True) == 0
    assert orchestrated.state["clash_tos"] == [True, False]


def test_resume_refuses_a_manifest_edited_under_a_written_step(orchestrated, capsys):
    _fail_then_resume(orchestrated)
    orchestrated.state["manifest"]["lat"] = 66.0  # step 1 already wrote 65.9
    assert orchestrated.go(apply=True, resume=True) == 2
    assert orchestrated.calls == []
    assert "station: ran" in capsys.readouterr().err


def test_resume_accepts_a_fix_to_the_step_that_failed(orchestrated):
    _fail_then_resume(orchestrated, fail_at=4)  # antenna install failed
    orchestrated.state["manifest"]["antenna"]["azimuth"] = 3.0
    assert orchestrated.go(apply=True, resume=True) == 0
    first = orchestrated.calls[0][1]
    assert first[:3] == ["move-device", "--subtype", "antenna"]
    assert first[first.index("--azimuth") + 1] == "3.0"


def test_resume_marks_a_half_written_install_done(orchestrated, capsys):
    """move-device joined the receiver, then died on the vitjun."""
    _fail_then_resume(orchestrated)
    orchestrated.look.install("gnss_receiver", "4108674", 300)
    assert orchestrated.go(apply=True, resume=True) == 0
    assert "receiver-install" not in _keys_run(orchestrated.calls)
    assert "already joined" in capsys.readouterr().err
    assert orchestrated.journal().completed["receiver-install"]["by_hand"] is False


def test_resume_reruns_the_failed_install_when_not_joined(orchestrated):
    _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True, resume=True) == 0
    assert _keys_run(orchestrated.calls)[0] == "receiver-install"


def test_a_killed_step_resumes_like_a_failed_one(orchestrated, monkeypatch):
    """Ctrl-C mid move-device: no exit code, but the journal still knows."""
    from receivers.cli import onboard_station as mod

    real = mod._run_cfg_subverb

    def killed(parser, argv):
        if argv[:3] == ["move-device", "--subtype", "gnss_receiver"]:
            raise KeyboardInterrupt
        return real(parser, argv)

    monkeypatch.setattr(mod, "_run_cfg_subverb", killed)
    with pytest.raises(KeyboardInterrupt):
        orchestrated.go(apply=True)
    assert orchestrated.journal().failed == "receiver-install"
    monkeypatch.setattr(mod, "_run_cfg_subverb", real)
    orchestrated.calls.clear()
    orchestrated.look.gps["GRNV"] = 500
    orchestrated.look.names[500] = "Grenivík"
    orchestrated.look.install("gnss_receiver", "4108674", 300)  # it had joined
    assert orchestrated.go(apply=True, resume=True) == 0
    assert "receiver-install" not in _keys_run(orchestrated.calls)


def test_mark_done_skips_a_step_finished_by_hand(orchestrated):
    _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True, resume=True, mark_done=["receiver-install"]) == 0
    assert "receiver-install" not in _keys_run(orchestrated.calls)
    assert orchestrated.journal().completed["receiver-install"]["by_hand"] is True


def test_step_one_half_written_resumes_with_mark_done_station(orchestrated):
    """add-tos-station created the station, then failed on the cfg write."""
    _fail_then_resume(orchestrated, fail_at=1)
    del orchestrated.look.devices[("gnss_receiver", "4108674")]  # intake never ran
    # plain resume: the marker is taken and step 1 is not journaled → refused
    assert orchestrated.go(apply=True, resume=True) == 2
    assert orchestrated.calls == []
    assert orchestrated.go(apply=True, resume=True, mark_done=["station"]) == 0
    assert orchestrated.state["clash_tos"][-1] is False
    assert _keys_run(orchestrated.calls)[0] == "receiver-intake"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resume": False, "mark_done": ["sim"]},  # --mark-done needs --resume
        {"resume": True, "mark_done": ["no-such-step"]},
    ],
)
def test_mark_done_misuse_is_refused(orchestrated, kwargs):
    _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True, **kwargs) == 2
    assert orchestrated.calls == []


def test_a_second_fresh_run_is_refused_while_a_journal_exists(orchestrated, capsys):
    _fail_then_resume(orchestrated)
    assert orchestrated.go(apply=True) == 2
    assert orchestrated.calls == []
    err = capsys.readouterr().err
    # refused by the journal guard itself, not only by the preflight's marker check
    assert "a previous onboarding run of GRNV exists" in err and "--resume" in err


def test_resume_without_a_journal_is_refused(orchestrated):
    assert orchestrated.go(apply=True, resume=True) == 2
    assert orchestrated.calls == []


def test_resume_of_a_completed_run_does_nothing(orchestrated):
    assert orchestrated.go(apply=True) == 0
    orchestrated.calls.clear()
    assert orchestrated.go(apply=True, resume=True) == 0
    assert orchestrated.calls == []


def test_resume_refuses_a_changed_date_start(orchestrated):
    _fail_then_resume(orchestrated)
    orchestrated.state["manifest"]["date_start"] = "2026-11-26T12:00:00"
    assert orchestrated.go(apply=True, resume=True) == 2
    assert orchestrated.calls == []


# -- preflight wiring ----------------------------------------------------------


@pytest.mark.parametrize("apply", [True, False])
def test_preflight_error_writes_nothing(orchestrated, apply, capsys):
    orchestrated.look.parents[100] = (777, "station", "VFLS")  # antenna elsewhere
    assert orchestrated.go(apply=apply) == 2
    assert orchestrated.calls == []
    assert orchestrated.journal() is None
    assert "installed at station VFLS" in capsys.readouterr().err


@pytest.mark.parametrize("apply", [True, False])
def test_unreadable_tos_fails_closed(orchestrated, apply):
    orchestrated.look.fail = True
    assert orchestrated.go(apply=apply) == 1
    assert orchestrated.calls == []


def test_skip_preflight_runs_without_tos_reads(orchestrated):
    orchestrated.look.fail = True
    assert orchestrated.go(apply=True, skip_preflight=True) == 0
    assert len(orchestrated.calls) == len([s for s in _full_plan() if s.argv])


def test_skip_preflight_is_refused_in_dry_run(orchestrated):
    assert orchestrated.go(apply=False, skip_preflight=True) == 2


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
    }
    notes = _okada_gamit_notes(m, "GRVK", "2026-11-25T21:10:19")
    lf = next(n for n in notes if "lfile." in n)
    # Grenivík's ECEF apriori + the 2026-11-25 noon GLOBK epoch.
    assert "GRVK_GPS" in lf
    assert "2477188.9466" in lf
    assert "-814243.7071" in lf
    assert "5801406.7460" in lf
    assert "2026.9000" in lf
    assert any("grvk" in n for n in notes if "list_ice" in n)  # shortest, not ice4
    assert any("grvk" in n for n in notes if "list_imo" in n)


def test_okada_gamit_notes_skips_without_coords():
    from receivers.cli.onboard_station import _okada_gamit_notes

    assert "skip" in _okada_gamit_notes({"lat": 65.9}, "GRVK")[0]


def test_post_onboarding_notes_name_the_real_area_section(monkeypatch):
    """SVHC: the hint said regional_areas.svinafellsheidi — it is a
    monitoring area. The section is now read from station_areas.yaml."""
    from receivers.cli import onboard_station as mod

    monkeypatch.setattr(
        mod, "_area_section", lambda a: {"svinafellsheidi": "monitoring_areas"}.get(a)
    )
    notes = mod._post_onboarding_notes({"regional_area": "svinafellsheidi"}, "SVHC")
    area_note = next(n for n in notes if "station_areas.yaml" in n)
    assert "monitoring_areas.svinafellsheidi.stations" in area_note
    assert "regional_areas.svinafellsheidi" not in area_note
    notes = mod._post_onboarding_notes({"regional_area": "nowhere"}, "SVHC")
    assert "NOT found" in next(n for n in notes if "station_areas.yaml" in n)


def test_area_section_reads_station_areas_yaml(tmp_path, monkeypatch):
    from receivers.cli import onboard_station as mod
    from receivers.db import seeder

    y = tmp_path / "station_areas.yaml"
    y.write_text(
        "regional_areas:\n  vatnajokull:\n    stations: [SVIE]\n"
        "monitoring_areas:\n  svinafellsheidi:\n    stations: [SVIE]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(seeder, "resolve_areas_yaml", lambda: y)
    assert mod._area_section("svinafellsheidi") == "monitoring_areas"
    assert mod._area_section("vatnajokull") == "regional_areas"
    assert mod._area_section("nowhere") is None


def test_shortest_list_ice_is_chosen(tmp_path):
    from receivers.cli.onboard_station import _shortest_list_ice

    for i, n in enumerate([55, 56, 54, 56, 57, 56], start=1):
        (tmp_path / f"list_ice{i}").write_text("x\n" * n)
    (tmp_path / "list_ice6~~").write_text("x\n")  # backups never count
    assert _shortest_list_ice((str(tmp_path),)) == "list_ice3"
    assert _shortest_list_ice((str(tmp_path / "missing"),)) is None


def test_okada_notes_use_the_shortest_list_and_the_install_epoch(monkeypatch):
    from receivers.cli import onboard_station as mod

    monkeypatch.setattr(mod, "_shortest_list_ice", lambda *a: "list_ice1")
    m = {"lat": 63.99896505, "lon": -16.84019192, "height": 564.808}
    notes = mod._okada_gamit_notes(m, "SVHC", "2026-12-10T14:34:12")
    assert any("CAMP/list_ice1" in n and "svhc" in n for n in notes)
    assert not any("list_ice4" in n for n in notes)
    lf = next(n for n in notes if "lfile." in n)
    assert "2683691.1382" in lf and "2026.9411" in lf


def test_okada_epoch_follows_start_not_the_manifest(monkeypatch):
    """A bare manifest date_start used to fall back to TODAY for the epoch."""
    from receivers.cli import onboard_station as mod

    monkeypatch.setattr(mod, "_shortest_list_ice", lambda *a: None)
    m = {"lat": 64.0, "lon": -16.8, "height": 500.0, "date_start": "2020-01-01"}
    lf = next(
        n for n in mod._okada_gamit_notes(m, "SVHC", "2026-12-10") if "lfile." in n
    )
    assert "2026.9411" in lf
    assert any("list_ice<N>" in n for n in mod._okada_gamit_notes(m, "SVHC", None))


def test_marker_note_only_when_the_marker_differs():
    notes = _post_onboarding_notes({}, "SVHC", marker="SVHC")
    assert not any("setMarkerParameters" in n for n in notes)
    notes = _post_onboarding_notes({}, "SVHC", marker="TEST")
    assert any("setMarkerParameters" in n and "'TEST'" in n for n in notes)
    notes = _post_onboarding_notes({}, "SVHC")  # not probed → still listed
    assert any("setMarkerParameters" in n for n in notes)


def test_add_station_note_is_not_a_dry_run():
    notes = _post_onboarding_notes({}, "SVHC")
    add = next(n for n in notes if "add-station" in n)
    assert "--global --push --no-dry-run" in add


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


# -- preflight checks (pure, against FakeLookup) --------------------------------


def _preflight(look, *, serial="4108674", done=(), **overrides):
    import copy

    from receivers.cli.onboard_preflight import preflight

    m = copy.deepcopy(FULL_MANIFEST)
    for dotted, value in overrides.items():
        section, _, key = dotted.partition("__")
        if key:
            m[section][key] = value
        else:
            m[section] = value
    return [(f.level, f.text) for f in preflight(m, serial, set(done), look)]


def _errors(findings):
    return [t for lvl, t in findings if lvl == "error"]


def test_preflight_clean_warehouse_has_no_findings():
    assert _preflight(FakeLookup()) == []


def test_preflight_refuses_a_taken_marker():
    look = FakeLookup()
    look.markers.add("GRNV")
    assert "already exists in TOS" in _errors(_preflight(look))[0]


def test_preflight_refuses_intake_of_a_receiver_already_in_tos():
    look = FakeLookup()
    look.devices[("gnss_receiver", "4108674")] = _entity(300)
    assert "in_tos: true" in _errors(_preflight(look))[0]


def test_preflight_wants_an_in_tos_receiver_to_exist():
    errs = _errors(_preflight(FakeLookup(), receiver__in_tos=True))
    assert "no gnss_receiver" in errs[0] and "fuzzy" in errs[0]


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda lk: lk.devices.pop(("antenna", "0015")), "no antenna"),
        (lambda lk: lk.parents.update({100: (7, "station", "VFLS")}), "VFLS"),
        (
            lambda lk: lk.devices.update(
                {("antenna", "0015"): _entity(100, model="TRM59800.00")}
            ),
            "manifest says 'SEPVC6150L'",
        ),
        (
            lambda lk: lk.devices.update(
                {
                    ("antenna", "0015"): _entity(
                        100, model="SEPVC6150L", antenna_reference_point="TOP"
                    )
                }
            ),
            "antenna_reference_point",
        ),
        (lambda lk: lk.devices.pop(("radome", "A0390")), "no radome"),
        (lambda lk: lk.parents.update({101: (7, "station", "VFLS")}), "radome"),
        (
            lambda lk: lk.devices.update(
                {("radome", "A0390"): _entity(101, model="NONE")}
            ),
            "manifest says 'SCIS'",
        ),
    ],
)
def test_preflight_device_errors(mutate, needle):
    look = FakeLookup()
    mutate(look)
    errs = _errors(_preflight(look))
    assert len(errs) == 1 and needle in errs[0], errs


def test_preflight_model_compare_ignores_case_and_spacing():
    look = FakeLookup()
    look.devices[("antenna", "0015")] = _entity(100, model=" sepvc6150l ")
    assert _preflight(look) == []


def test_preflight_skips_what_the_journal_already_wrote():
    look = FakeLookup()
    look.gps["GRNV"] = 500
    look.names[500] = "Grenivík"
    look.devices.clear()  # every device step is done: none may be looked up
    done = {"station", "receiver-intake", "receiver-install", "antenna-install"}
    done |= {"radome-install", "antenna-arp"}
    assert _preflight(look, done=done) == []


def test_preflight_resume_checks_the_station_is_ours():
    look = FakeLookup()
    assert "no GPS station" in _errors(_preflight(look, done={"station"}))[0]
    look.gps["GRNV"] = 500
    look.names[500] = "Grenivík-Hús"
    assert "another station" in _errors(_preflight(look, done={"station"}))[0]


def test_preflight_tolerates_a_device_already_at_this_station():
    look = FakeLookup()
    look.gps["GRNV"] = 500
    look.names[500] = "Grenivík"
    look.parents[100] = (500, "station", "GRNV")
    findings = _preflight(look, done={"station"})
    assert _errors(findings) == [] and "already installed" in findings[0][1]


def test_tos_lookup_turns_read_failures_into_unavailable(monkeypatch):
    from receivers.cli import onboard_preflight as pf

    look = pf.TosLookup.__new__(pf.TosLookup)

    class Boom:
        def _request(self, *a, **k):
            raise ConnectionError("no route to host")

        def find_station_by_marker(self, *a, **k):
            raise ConnectionError("no route to host")

        def find_device_by_serial(self, *a, **k):
            raise ConnectionError("no route to host")

    look._w = Boom()
    for call in (
        lambda: look.marker_taken("GRNV"),
        lambda: look.gps_station("GRNV"),
        lambda: look.device("antenna", "0015"),
        lambda: look.open_parent(1),
        lambda: look.entity_name(1),
    ):
        with pytest.raises(pf.PreflightUnavailableError):
            call()


def test_marker_taken_fails_closed_when_one_live_search_errors():
    """The writer's own lookup would skip the domain and ask the lagging index."""
    from receivers.cli import onboard_preflight as pf

    class HalfDown:
        def _request(self, method, endpoint, **k):
            if "meteorological" in endpoint:
                raise ConnectionError("502 Bad Gateway")
            return []

        def find_station_by_marker(self, *a, **k):
            return None  # the fuzzy fallback: "free"

    look = pf.TosLookup.__new__(pf.TosLookup)
    look._w = HalfDown()
    with pytest.raises(pf.PreflightUnavailableError, match="meteorological"):
        look.marker_taken("GRNV")


def test_marker_taken_fails_closed_when_the_fallback_errors():
    from receivers.cli import onboard_preflight as pf

    class FallbackDown:
        def _request(self, *a, **k):
            return []  # every live domain: no such marker

        def find_station_by_marker(self, *a, **k):
            raise ConnectionError("basic_search timed out")

    look = pf.TosLookup.__new__(pf.TosLookup)
    look._w = FallbackDown()
    with pytest.raises(pf.PreflightUnavailableError, match="basic_search"):
        look.marker_taken("GRNV")


def test_marker_taken_sees_an_open_marker_in_any_domain():
    from receivers.cli import onboard_preflight as pf

    class Hydro:
        def _request(self, method, endpoint, **k):
            if "hydrological" not in endpoint:
                return []
            return {
                "objects": [
                    {
                        "attributes": [
                            {"code": "marker", "value": "grnv", "date_to": None}
                        ]
                    }
                ]
            }

        def find_station_by_marker(self, *a, **k):
            raise AssertionError("not reached: the live search already answered")

    look = pf.TosLookup.__new__(pf.TosLookup)
    look._w = Hydro()
    assert look.marker_taken("GRNV") is True


def test_preflight_warns_when_tos_has_no_model():
    look = FakeLookup()
    look.devices[("antenna", "0015")] = _entity(100)
    findings = _preflight(look)
    assert findings == [("warn", findings[0][1])] and "no model" in findings[0][1]


# -- journal ----------------------------------------------------------------------


def test_journal_round_trips_atomically(tmp_path, monkeypatch):
    from receivers.cli.onboard_journal import Journal

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    j = Journal("grnv", START, "4108674", [65.9, -18.1, 45.2])
    j.mark_done("station", ["add-tos-station", "GRNV", "--no-dry-run"])
    j.mark_failed("receiver-intake")
    back = Journal.load("GRNV")
    assert back == j
    assert back.completed["station"]["argv"] == ["add-tos-station", "GRNV"]
    assert [p.name for p in j.path.parent.iterdir()] == ["GRNV.json"]


def test_journal_refuses_an_unknown_version(tmp_path, monkeypatch):
    import json

    from receivers.cli.onboard_journal import Journal, journal_path

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = journal_path("GRNV")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 99, "station_id": "GRNV"}))
    with pytest.raises(ValueError, match="version 99"):
        Journal.load("GRNV")


def test_journal_drift_ignores_the_mode_flag_and_by_hand_steps(tmp_path, monkeypatch):
    from receivers.cli.onboard_journal import Journal

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    j = Journal("GRNV", START)
    j.mark_done("monument", ["add-monument", "--height", "1.2", "--no-dry-run"])
    j.mark_done("sim", ["replace-sim"], by_hand=True)
    assert j.drift("monument", ["add-monument", "--height", "1.2"]) is None
    assert j.drift("monument", ["add-monument", "--height", "1.3"]) == [
        "add-monument",
        "--height",
        "1.2",
    ]
    assert j.drift("sim", ["replace-sim", "--station", "X"]) is None
    assert j.drift("antenna-install", ["move-device"]) is None


def test_every_plan_step_has_a_stable_key():
    from receivers.cli.onboard_station import STEP_KEYS

    plan = _full_plan()
    pf = _port_forward_step(
        {**FULL_MANIFEST, "receiver": {"lan_ip": "192.168.1.5"}}, dry_run=False
    )
    keys = [s.key for s in plan] + [pf.key]
    assert len(set(keys)) == len(keys)
    assert set(keys) == set(STEP_KEYS.values())


# -- site-log fields backed by the TOS codes created 2026-11-28 ------------------


@pytest.mark.parametrize(
    "reply, expected",
    [
        (
            "$R: getElevationMask\r\n  ElevationMask, Tracking, 0\r\n"
            "  ElevationMask, PVT, 0\r\nIP14>",
            0.0,
        ),  # ELDC, verbatim
        ("  ElevationMask, PVT, 10\n  ElevationMask, Tracking, 5\n", 5.0),
        ("$R? getElevationMask: Not authorized!", None),
        ("", None),
    ],
)
def test_parse_elevation_mask_reads_the_tracking_line(reply, expected):
    from receivers.cli.onboard_station import parse_elevation_mask

    assert parse_elevation_mask(reply) == expected


def _cutoff_value(calls):
    for _, argv in calls:
        if "elevation_cutoff" in argv:
            return argv[argv.index("--value") + 1]
    return None


def test_the_probed_cutoff_is_written_and_journaled(orchestrated):
    orchestrated.state["cutoff"] = 5.0
    assert orchestrated.go(apply=True) == 0
    assert _cutoff_value(orchestrated.calls) == "5.0"
    assert orchestrated.journal().elevation_cutoff == 5.0


def test_a_manifest_cutoff_wins_and_skips_the_probe(orchestrated):
    orchestrated.state["manifest"]["receiver"]["elevation_cutoff"] = 10
    assert orchestrated.go(apply=True) == 0
    assert _cutoff_value(orchestrated.calls) == "10.0"
    assert orchestrated.state["cutoff_probes"] == 0


def test_an_unreadable_cutoff_writes_nothing_and_says_so(orchestrated, capsys):
    orchestrated.state["cutoff"] = None
    assert orchestrated.go(apply=True) == 0
    assert _cutoff_value(orchestrated.calls) is None
    assert "0 deg default" in capsys.readouterr().err


def test_a_non_septentrio_receiver_is_not_asked(orchestrated):
    orchestrated.state["manifest"]["receiver"]["type"] = "NetR9"
    assert orchestrated.go(apply=True) == 0
    assert orchestrated.state["cutoff_probes"] == 0
    assert _cutoff_value(orchestrated.calls) is None


def test_resume_reuses_the_journaled_cutoff(orchestrated):
    orchestrated.state["cutoff"] = 5.0
    _fail_then_resume(orchestrated)
    orchestrated.state["cutoff"] = 15.0  # a re-probe would differ
    probes = orchestrated.state["cutoff_probes"]
    assert orchestrated.go(apply=True, resume=True) == 0
    assert orchestrated.state["cutoff_probes"] == probes
    assert _cutoff_value(orchestrated.calls) == "5.0"


@pytest.mark.parametrize(
    "value, ok", [("51-200 cm", True), ("Over  200 CM", True), ("2 m", False)]
)
def test_fracture_spacing_is_the_tos_enum(tmp_path, value, ok):
    path = _write_manifest(
        tmp_path,
        f"station_id: GRNV\nname: Grenivík\ngeology:\n  fracture_spacing: {value}\n",
    )
    if ok:
        m = load_manifest(path)
        assert m["geology"]["fracture_spacing"] == " ".join(value.split()).lower()
    else:
        with pytest.raises(ValueError, match="fracture_spacing"):
            load_manifest(path)


def test_fracture_spacing_is_not_called_a_catalog_default(orchestrated, capsys):
    orchestrated.state["manifest"]["geology"].pop("fracture_spacing")
    assert orchestrated.go(apply=False) == 0
    assert "geology." not in capsys.readouterr().err


@pytest.mark.parametrize(
    "code, have",
    [("cable_type", "RG214"), ("cable_length", "10")],
)
def test_preflight_catches_a_cable_value_already_different(code, have):
    look = FakeLookup()
    look.devices[("antenna", "0015")] = _entity(100, model="SEPVC6150L", **{code: have})
    errs = _errors(_preflight(look))
    assert len(errs) == 1 and code in errs[0]


def test_preflight_compares_cable_length_as_a_number():
    look = FakeLookup()
    look.devices[("antenna", "0015")] = _entity(
        100, model="SEPVC6150L", cable_length="30"
    )
    assert _preflight(look) == []


def test_printed_commands_survive_copy_paste():
    """The failure message says to paste these; values contain spaces."""
    import shlex

    for step in _full_plan():
        if step.argv:
            words = shlex.split(step.command_line())
            assert words[2:] == step.argv, step.title


def test_cutoff_probe_retries_a_lost_reply(monkeypatch):
    """First reply empty (a concurrent session), second complete."""
    from receivers.cli import onboard_station as mod
    from receivers.septentrio import tcp_client

    replies = iter(["", "  ElevationMask, Tracking, 0\n  ElevationMask, PVT, 0\n"])

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def connect(self):
            return True

        def send_command(self, cmd, wait_time=0.0):
            return next(replies)

        def disconnect(self):
            pass

    monkeypatch.setattr(tcp_client, "PolaRX5TCPClient", FakeClient)
    assert mod._probe_elevation_cutoff("10.0.0.1", 28784) == 0.0


# ---------------------------------------------------------------------------
# Position chain (SVHC 2026-12-10: the probe returned 0/0/0 and the plan
# carried it into add-tos-station, lfile. and station_coord.xyz)
# ---------------------------------------------------------------------------


def _without_coords(orchestrated):
    for k in ("lat", "lon", "height"):
        orchestrated.state["manifest"].pop(k)


@pytest.mark.parametrize("apply", [False, True])
def test_no_position_anywhere_refuses_before_any_write(orchestrated, apply):
    _without_coords(orchestrated)  # and the fixture's probe returns None
    assert orchestrated.go(apply=apply) == 2
    assert orchestrated.calls == []
    assert orchestrated.journal() is None


def test_probed_position_is_passed_as_provisional(orchestrated, monkeypatch):
    from receivers.cli import onboard_station as mod

    _without_coords(orchestrated)
    monkeypatch.setattr(
        mod, "_probe_position", lambda *a: (63.99896505, -16.84019192, 564.808, "pvt")
    )
    assert orchestrated.go(apply=True) == 0
    station = orchestrated.calls[0][1]
    assert station[0] == "add-tos-station"
    assert _flag(station, "--lat") == "63.99896505"
    assert "--coords-provisional" in station
    j = orchestrated.journal()
    assert j.position == [63.99896505, -16.84019192, 564.808]
    assert j.position_provisional is True


def test_manifest_position_is_not_provisional(orchestrated):
    assert orchestrated.go(apply=True) == 0
    assert "--coords-provisional" not in orchestrated.calls[0][1]
    assert orchestrated.journal().position_provisional is False


def test_manifest_zero_position_is_refused(tmp_path):
    path = _write_manifest(
        tmp_path, "station_id: GRNV\nname: Grenivík\nlat: 0\nlon: 0\nheight: 0\n"
    )
    with pytest.raises(ValueError, match="empty static slot"):
        load_manifest(path)


# ---------------------------------------------------------------------------
# participants: list or comma string → one comma string in every argv
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["[bgo@vedur.is, jbf@vedur.is]", "'bgo@vedur.is, jbf@vedur.is'"],
)
def test_participants_list_or_string_normalised(tmp_path, value):
    path = _write_manifest(
        tmp_path, f"station_id: GRNV\nname: Grenivík\nparticipants: {value}\n"
    )
    assert load_manifest(path)["participants"] == "bgo@vedur.is,jbf@vedur.is"


@pytest.mark.parametrize("value", ["[bgo]", "[1, 2]", "''"])
def test_participants_must_be_emails(tmp_path, value):
    path = _write_manifest(
        tmp_path, f"station_id: GRNV\nname: Grenivík\nparticipants: {value}\n"
    )
    with pytest.raises(ValueError, match="participants must be e-mail"):
        load_manifest(path)


def test_participants_list_reaches_every_visit_argv_as_one_string(orchestrated):
    orchestrated.state["manifest"]["participants"] = ["bgo@vedur.is", "jbf@vedur.is"]
    assert orchestrated.go(apply=True) == 0
    with_p = [argv for _, argv in orchestrated.calls if "--participants" in argv]
    assert with_p, "no step carried --participants"
    for argv in with_p:
        assert _flag(argv, "--participants") == "bgo@vedur.is,jbf@vedur.is"
        assert all(isinstance(a, str) for a in argv)


# ---------------------------------------------------------------------------
# Dry-run plan pin (SVHC 2026-12-10: dry-run said 14:34:11, the real run
# re-derived 14:34:12, and the hand-run router/SIM landed a second off)
# ---------------------------------------------------------------------------


@pytest.fixture
def uptime_derived(orchestrated, monkeypatch):
    """Manifest dates the install from uptime; each run 'derives' state['derived']."""
    from receivers.cli import onboard_station as mod

    m = orchestrated.state["manifest"]
    m.pop("date_start")
    m["date_from_uptime"] = True
    orchestrated.state["uptime"] = 19404
    orchestrated.state["derived"] = "2026-12-10T14:34:11"
    monkeypatch.setattr(
        mod,
        "derive_start_time",
        lambda *a: (orchestrated.state["derived"], "receiver uptime (19404s ago)"),
    )
    return orchestrated


def _station_start(calls):
    return _flag(calls[0][1], "--date-start")


def test_apply_reuses_the_dry_run_instant(uptime_derived):
    o = uptime_derived
    assert o.go(apply=False) == 0
    o.state["derived"] = "2026-12-10T14:34:12"  # probe jitter
    assert o.go(apply=True) == 0
    assert _station_start(o.calls) == "2026-12-10T14:34:11"
    dated = [a for _, a in o.calls if "--date" in a or "--date-start" in a]
    assert dated
    for a in dated:
        want = (
            "2026-12-10T14:33:11" if a[0] == "add-receiver" else "2026-12-10T14:34:11"
        )
        assert _flag(a, "--date" if "--date" in a else "--date-start") == want, a[0]
    assert o.journal().start == "2026-12-10T14:34:11"


def test_reboot_since_the_dry_run_refuses(uptime_derived):
    o = uptime_derived
    assert o.go(apply=False) == 0
    o.state["derived"] = "2026-12-10T19:02:40"  # receiver power-cycled
    assert o.go(apply=True) == 2
    assert o.calls == [] and o.journal() is None


def test_changed_manifest_does_not_reuse_the_pin(uptime_derived):
    o = uptime_derived
    assert o.go(apply=False) == 0
    o.state["manifest"]["name"] = "Grenivík II"
    o.state["derived"] = "2026-12-10T14:34:12"
    assert o.go(apply=True) == 0
    assert _station_start(o.calls) == "2026-12-10T14:34:12"


def test_swapped_receiver_since_the_dry_run_refuses(uptime_derived, monkeypatch):
    import types

    from receivers.cli import onboard_station as mod

    o = uptime_derived
    assert o.go(apply=False) == 0
    monkeypatch.setattr(
        mod,
        "_probe_identity",
        lambda *a: types.SimpleNamespace(
            serial="9999999", model_raw="POLARX5", firmware_version="5.7.0"
        ),
    )
    assert o.go(apply=True) == 2
    assert o.calls == []


def test_probed_position_is_pinned_too(uptime_derived, monkeypatch):
    from receivers.cli import onboard_station as mod

    o = uptime_derived
    _without_coords(o)
    fixes = iter([(64.0, -16.8, 564.808, "pvt"), (64.0000001, -16.8, 564.9, "pvt")])
    monkeypatch.setattr(mod, "_probe_position", lambda *a: next(fixes))
    assert o.go(apply=False) == 0
    assert o.go(apply=True) == 0
    assert _flag(o.calls[0][1], "--height") == "564.808"


def test_apply_drops_the_pin_once_the_journal_holds_it(uptime_derived):
    from receivers.cli.onboard_journal import plan_path

    o = uptime_derived
    assert o.go(apply=False) == 0
    assert plan_path("GRNV").exists()
    assert o.go(apply=True) == 0
    assert not plan_path("GRNV").exists()


def test_dry_run_notes_get_the_probed_marker_and_the_install_epoch(
    orchestrated, monkeypatch, capsys
):
    """The WIRING: the orchestrator must hand the notes the probed MarkerName
    and the resolved instant (START = 2026-11-25 → epoch 2026.9000)."""
    import types

    from receivers.cli import onboard_station as mod

    monkeypatch.setattr(mod, "_shortest_list_ice", lambda *a: "list_ice1")
    monkeypatch.setattr(
        mod,
        "_probe_identity",
        lambda *a: types.SimpleNamespace(
            serial="4108674",
            model_raw="POLARX5",
            firmware_version="5.7.0",
            marker_name="GRNV",
        ),
    )
    assert orchestrated.go(apply=False) == 0
    out = capsys.readouterr().out
    assert "setMarkerParameters" not in out
    assert "2026.9000 NEED TO UPDATE" in out


# ---------------------------------------------------------------------------
# One install visit (SVHC 2026-12-10: 6019 from the receiver move with only
# the default participant, 6020 from replace-modem with none)
# ---------------------------------------------------------------------------

VISIT_TITLES_THAT_USED_TO_WRITE_ONE = (
    "receiver install",
    "antenna install",
    "radome install (site log §4)",
    "router (modem)",
    "SIM",
)


def test_device_steps_write_no_visit_of_their_own():
    by_title = {s.title: s for s in _full_plan()}
    for title in VISIT_TITLES_THAT_USED_TO_WRITE_ONE:
        assert "--no-vitjun" in by_title[title].argv, title


def test_one_install_visit_last_with_participants_and_instant():
    import copy

    m = copy.deepcopy(FULL_MANIFEST)
    m["participants"] = "bgo@vedur.is,jbf@vedur.is"
    plan = build_plan(m, "4108674", START, False, elevation_cutoff=0.0)
    visits = [s for s in plan if s.argv and s.argv[0] == "visit"]
    assert len(visits) == 1 and plan[-1] is visits[0]
    argv = visits[0].argv
    assert _flag(argv, "--station") == "GRNV"
    assert _flag(argv, "--work") == "Station GRNV install"
    assert _flag(argv, "--date") == START
    assert _flag(argv, "--participants") == "bgo@vedur.is,jbf@vedur.is"
    assert _flag(argv, "--type") == "onsite"
    assert _flag(argv, "--reason") == "change"
    comment = _flag(argv, "--comment")
    assert "4108674" in comment and "0015" in comment and "A0390" in comment


def test_visit_argv_parses_through_the_real_cfg_parser():
    """The argv must be accepted by `cfg visit` itself (a flag typo would only
    surface at the END of a real run, after every device was written)."""
    from receivers.cli import onboard_station as mod

    visit = _full_plan()[-1]
    ns = mod._build_cfg_parser().parse_args(["cfg", *visit.argv])
    assert ns.station == "GRNV" and ns.work == "Station GRNV install"
    assert ns.no_dry_run is True


def test_replace_modem_accepts_no_vitjun():
    from receivers.cli import onboard_station as mod

    ns = mod._build_cfg_parser().parse_args(
        ["cfg", "replace-modem", "--station", "GRNV", "--no-vitjun"]
    )
    assert ns.no_vitjun is True


def test_replace_modem_cli_passes_no_vitjun_through(monkeypatch):
    """The CLI flag must reach ops.replace_modem as skip_vitjun=True."""
    from receivers.cfg import operations as ops
    from receivers.cli import cfg as cfgmod
    from receivers.cli import onboard_station as mod

    seen = {}

    def fake(station_id, **kw):
        seen.update(kw)
        raise ops.CfgOperationError("stop here")

    monkeypatch.setattr(ops, "replace_modem", fake)
    ns = mod._build_cfg_parser().parse_args(
        [
            "cfg",
            "replace-modem",
            "--station",
            "GRNV",
            "--new-serial",
            "6224E2844118",
            "--new-model",
            "Milesight UR32L",
            "--no-vitjun",
        ]
    )
    assert cfgmod.cmd_cfg_replace_modem(ns) == 1
    assert seen.get("skip_vitjun") is True


def test_resume_marks_an_already_written_visit_done(orchestrated):
    o = orchestrated
    o.state["fail_at"] = len([s for s in _full_plan() if s.argv])  # the visit
    assert o.go(apply=True) == 1
    assert o.journal().failed == "install-visit"
    o.look.gps["GRNV"] = 500
    o.look.visit_rows[500] = [
        {"id": 7001, "work": "Station GRNV install", "start_time": START}
    ]
    o.state["fail_at"] = None
    n = len(o.calls)
    assert o.go(apply=True, resume=True) == 0
    assert all(argv[0] != "visit" for _, argv in o.calls[n:])
    assert o.journal().complete


def test_resume_refuses_over_a_half_written_visit(orchestrated, capsys):
    o = orchestrated
    o.state["fail_at"] = len([s for s in _full_plan() if s.argv])
    assert o.go(apply=True) == 1
    o.look.gps["GRNV"] = 500
    o.look.visit_rows[500] = [{"id": 7002, "work": None, "start_time": START}]
    o.state["fail_at"] = None
    n = len(o.calls)
    assert o.go(apply=True, resume=True) == 1
    assert o.calls[n:] == []
    assert "visit --id 7002" in capsys.readouterr().err


def test_resume_reruns_the_visit_when_none_was_written(orchestrated):
    o = orchestrated
    o.state["fail_at"] = len([s for s in _full_plan() if s.argv])
    assert o.go(apply=True) == 1
    o.look.gps["GRNV"] = 500
    o.state["fail_at"] = None
    n = len(o.calls)
    assert o.go(apply=True, resume=True) == 0
    assert [a[0] for _, a in o.calls[n:]] == ["visit"]


# ---------------------------------------------------------------------------
# Router from the manifest (SVHC 2026-12-10: a Milesight — the RutOS probe
# does not apply, so modem + SIM were run by hand, a second off)
# ---------------------------------------------------------------------------

MILESIGHT = {
    "type": "milesight",
    "ip": "10.6.2.12",
    "serial": "6224E2844118",
    "iccid": "89354010260601230041",
    "provider": "Síminn",
}


def _milesight_manifest(**router):
    import copy

    m = copy.deepcopy(FULL_MANIFEST)
    m["router"] = {**MILESIGHT, **router}
    return m


def _router_manifest_errors(tmp_path, router_yaml: str):
    path = _write_manifest(
        tmp_path, "station_id: SVHC\nname: Svínafellsheiði\nrouter:\n" + router_yaml
    )
    with pytest.raises(ValueError) as exc:
        load_manifest(path)
    return str(exc.value)


@pytest.mark.parametrize(
    "router_yaml, expected",
    [
        ("  type: milesight\n  iccid: '89354010260601230041'\n", "needs router.ip"),
        ("  type: milesight\n  ip: 10.6.2.12\n  probe: 10.6.2.12\n", "Teltonika"),
        ("  type: milesight\n  ip: 10.6.2.12\n  iccid: '8935'\n", "18–22 digit"),
        (
            "  type: milesight\n  ip: 10.6.2.12\n  iccid: 89354010260601230041\n",
            "quoted",
        ),
        ("  probe: 10.4.1.250\n  iccid: '89354010260601230041'\n", "Milesight-only"),
        ("  type: cisco\n  ip: 10.6.2.12\n", "router.type must be one of"),
        ("  type: teltonika\n", "needs router.probe"),
    ],
)
def test_router_manifest_validation(tmp_path, router_yaml, expected):
    assert expected in _router_manifest_errors(tmp_path, router_yaml)


def test_milesight_manifest_loads(tmp_path):
    path = _write_manifest(
        tmp_path,
        "station_id: SVHC\nname: Svínafellsheiði\nrouter:\n  type: milesight\n"
        "  ip: 10.6.2.12\n  iccid: '89354010260601230041'\n",
    )
    assert load_manifest(path)["router"]["type"] == "milesight"


def test_milesight_router_steps_from_the_manifest():
    plan = build_plan(_milesight_manifest(), "4104006", START, False)
    by = {s.title: s for s in plan}
    modem, sim = by["router (modem)"].argv, by["SIM"].argv
    assert modem[0] == "replace-modem" and "--probe" not in modem
    assert _flag(modem, "--new-serial") == "6224E2844118"
    assert _flag(modem, "--new-model") == "Milesight UR32L"
    assert _flag(modem, "--router-type") == "Milesight UR32L"
    assert _flag(modem, "--manufacturer") == "Milesight"
    assert _flag(modem, "--ip") == "10.6.2.12"
    assert sim[0] == "replace-sim" and "--probe" not in sim
    assert _flag(sim, "--serial") == "89354010260601230041"
    assert _flag(sim, "--ip") == "10.6.2.12"
    assert _flag(sim, "--provider") == "Síminn"
    assert _flag(sim, "--model") == "sim kort"
    for argv in (modem, sim):
        assert _flag(argv, "--date") == START
        assert "--no-vitjun" in argv and "--no-dry-run" in argv
    comment = _flag(plan[-1].argv, "--comment")
    assert "6224E2844118" in comment and "89354010260601230041" in comment


def test_milesight_steps_parse_through_the_real_parser():
    from receivers.cli import onboard_station as mod

    parser = mod._build_cfg_parser()
    for step in build_plan(_milesight_manifest(), "4104006", START, False):
        if step.argv and step.runner == "cfg":
            parser.parse_args(["cfg", *step.argv])


def test_milesight_without_iccid_skips_only_the_sim():
    m = _milesight_manifest()
    m["router"].pop("iccid")
    by = {s.title: s for s in build_plan(m, "4104006", START, False)}
    assert by["SIM"].argv == [] and "iccid" in by["SIM"].note
    assert by["router (modem)"].argv


def test_milesight_needs_no_port_forward_pre_step():
    m = _milesight_manifest()
    m["receiver"] = {"probe": "10.6.2.12", "lan_ip": "192.168.100.60"}
    assert _port_forward_step(m, dry_run=False) is None


def test_milesight_serial_is_read_from_the_router(orchestrated, monkeypatch):
    from receivers.cli import onboard_station as mod

    router = dict(MILESIGHT)
    router.pop("serial")
    orchestrated.state["manifest"]["router"] = router
    monkeypatch.setattr(mod, "_milesight_serial", lambda ip: "6224E2844118")
    assert orchestrated.go(apply=True) == 0
    modem = next(a for _, a in orchestrated.calls if a[0] == "replace-modem")
    assert _flag(modem, "--new-serial") == "6224E2844118"


def test_unreadable_milesight_serial_skips_the_modem(orchestrated, monkeypatch):
    from receivers.cli import onboard_station as mod

    router = dict(MILESIGHT)
    router.pop("serial")
    orchestrated.state["manifest"]["router"] = router
    monkeypatch.setattr(mod, "_milesight_serial", lambda ip: None)
    assert orchestrated.go(apply=True) == 0
    assert all(a[0] != "replace-modem" for _, a in orchestrated.calls)
    assert any(a[0] == "replace-sim" for _, a in orchestrated.calls)


def test_milesight_serial_parser_finds_sn(monkeypatch):
    """_milesight_serial walks the yruo_status summary for 'sn' (as read live
    from SVHC's UR32L, 2026-12-10)."""
    from receivers.cfg import milesight_api
    from receivers.cli import onboard_station as mod

    class Client:
        def __init__(self, ip):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def connect(self):
            return self

        def get_config(self, core, base=None):
            assert (core, base) == ("yruo_status", "summary")
            return [{"type": "x", "value": {"system": {"sn": "6224E2844118"}}}]

    monkeypatch.setattr(milesight_api, "MilesightClient", Client)
    assert mod._milesight_serial("10.6.2.12") == "6224E2844118"


# ---------------------------------------------------------------------------
# Phase 5 — auto-intake by serial, refuse on a near match
# ---------------------------------------------------------------------------


def _intake(manifest=None, serial="4108674", done=(), look=None):
    import copy

    from receivers.cli.onboard_preflight import plan_intake

    m = copy.deepcopy(manifest or FULL_MANIFEST)
    return plan_intake(m, serial, set(done), look or FakeLookup())


def _errs(findings):
    return [f.text for f in findings if f.level == "error"]


def test_canon_serial_collapses_spelling_noise():
    from receivers.cli.onboard_preflight import canon_serial

    assert canon_serial("sn 0015") == canon_serial("15") == canon_serial("0015")
    assert canon_serial("S/N 3013482") == "3013482"
    assert canon_serial("A-0390") == canon_serial("a0390")
    assert canon_serial("00") == "0" and canon_serial("") == ""
    assert canon_serial("4108674") != canon_serial("4108675")


def test_a_receiver_tos_lacks_is_taken_in():
    intake, findings = _intake()
    assert "receiver" in intake and not findings


def test_a_receiver_tos_holds_is_not_taken_in():
    look = FakeLookup()
    look.devices[("gnss_receiver", "4108674")] = _entity(7)
    intake, findings = _intake(look=look)
    assert "receiver" not in intake and not findings


def test_a_stocked_antenna_and_radome_are_not_taken_in():
    intake, findings = _intake()
    assert not {"antenna", "radome", "antenna-station"} & intake and not findings


@pytest.mark.parametrize(
    "subtype, hit",
    [
        ("gnss_receiver", (7, "gnss_receiver", "SN 4108674")),  # spelled differently
        ("gnss_receiver", (7, "antenna", "4108674")),  # same serial, wrong type
    ],
)
def test_a_near_receiver_match_refuses_instead_of_creating(subtype, hit):
    look = FakeLookup()
    look.near_hits["4108674"] = [hit]
    intake, findings = _intake(look=look)
    assert "receiver" not in intake
    (err,) = _errs(findings)
    assert "Did you mean" in err and f"id {hit[0]}" in err and repr(hit[2]) in err


def test_a_near_antenna_match_refuses_instead_of_creating():
    look = FakeLookup()
    del look.devices[("antenna", "0015")]
    look.near_hits["0015"] = [(9, "antenna", "15")]
    intake, findings = _intake(look=look)
    assert "antenna" not in intake
    assert any("'15'" in e and "id 9" in e for e in _errs(findings))


def test_a_found_device_is_not_searched_for_near_matches():
    look = FakeLookup()
    look.near_hits["0015"] = [(9, "antenna", "15")]  # would refuse if consulted
    _, findings = _intake(look=look)
    assert not findings


def test_an_exact_hit_the_exact_lookup_missed_still_refuses():
    """The two searches disagree: never create beside a unit that may exist."""
    look = FakeLookup()
    del look.devices[("antenna", "0015")]
    look.near_hits["0015"] = [(100, "antenna", "0015")]
    intake, findings = _intake(look=look)
    assert "antenna" not in intake and _errs(findings)


def test_in_tos_with_no_such_receiver_is_an_error():
    import copy

    m = copy.deepcopy(FULL_MANIFEST)
    m["receiver"]["in_tos"] = True
    intake, findings = _intake(m)
    assert "receiver" not in intake
    assert any("in_tos" in e for e in _errs(findings))


def test_a_missing_antenna_and_radome_are_taken_in_together():
    look = FakeLookup()
    look.devices.clear()
    intake, findings = _intake(look=look)
    assert {"antenna", "radome"} <= intake and not findings
    plan = {s.title: s for s in _plan(intake)}
    argv = plan["antenna warehouse intake"].argv
    assert argv[:2] == ["add-antenna", "--warehouse"]
    assert _flag(argv, "--serial") == "0015" and _flag(argv, "--model") == "SEPVC6150L"
    assert (
        _flag(argv, "--radome") == "SCIS" and _flag(argv, "--radome-serial") == "A0390"
    )
    assert _flag(argv, "--date-start") == "2026-11-25T11:59:00"
    # ...and both are then installed by serial, like any stocked unit.
    assert plan["antenna install"].argv[:3] == ["move-device", "--subtype", "antenna"]
    assert _flag(plan["radome install (site log §4)"].argv, "--serial") == "A0390"


def test_a_missing_antenna_with_a_stocked_radome_takes_in_the_antenna_only():
    look = FakeLookup()
    del look.devices[("antenna", "0015")]
    intake, findings = _intake(look=look)
    assert "antenna" in intake and "radome" not in intake and not findings
    argv = {s.title: s for s in _plan(intake)}["antenna warehouse intake"].argv
    assert _flag(argv, "--radome") == "NONE" and "--radome-serial" not in argv


def test_a_missing_radome_under_a_stocked_antenna_is_an_error():
    look = FakeLookup()
    del look.devices[("radome", "A0390")]
    intake, findings = _intake(look=look)
    assert "radome" not in intake
    assert any("no radome-only intake" in e for e in _errs(findings))


def _plan(intake, manifest=None):
    import copy

    return build_plan(
        copy.deepcopy(manifest or FULL_MANIFEST),
        "4108674",
        START,
        False,
        elevation_cutoff=0.0,
        intake=intake,
    )


def _synthetic_manifest(**radome):
    import copy

    m = copy.deepcopy(FULL_MANIFEST)
    del m["antenna"]["serial"]
    m["antenna"].pop("radome_serial")
    m["antenna"].update(radome)
    return m


def test_an_unknown_antenna_serial_is_created_at_the_station():
    m = _synthetic_manifest()
    intake, findings = _intake(m)
    assert {"antenna-station", "radome"} <= intake and not findings
    plan = {s.title: s for s in _plan(intake, m)}
    argv = plan["antenna install"].argv
    assert argv[:3] == ["add-antenna", "--station", "GRNV"]
    assert "--serial" not in argv  # → synthetic antenna-GRNV-<date>
    assert _flag(argv, "--date-start") == START
    assert _flag(argv, "--radome") == "SCIS" and "--radome-serial" not in argv
    assert _flag(argv, "--antenna-height") == "0.0083"
    assert _flag(argv, "--azimuth") == "2.5"
    assert not plan["antenna warehouse intake"].argv
    assert not plan["radome install (site log §4)"].argv  # created with it
    # The site-log attributes still land on the (open) antenna.
    assert plan["antenna reference point (site log §4)"].argv


def test_an_unknown_antenna_with_a_stocked_radome_moves_the_radome():
    m = _synthetic_manifest(radome_serial="A0390")
    intake, findings = _intake(m)
    assert "radome" not in intake and not findings
    plan = {s.title: s for s in _plan(intake, m)}
    assert _flag(plan["antenna install"].argv, "--radome") == "NONE"
    rad = plan["radome install (site log §4)"].argv
    assert rad[:3] == ["move-device", "--subtype", "radome"]


def test_an_unknown_antenna_with_a_new_radome_serial_creates_it():
    m = _synthetic_manifest(radome_serial="B777")
    intake, _ = _intake(m)
    argv = {s.title: s for s in _plan(intake, m)}["antenna install"].argv
    assert _flag(argv, "--radome-serial") == "B777"


def test_manifest_allows_a_synthetic_antenna_but_needs_its_model(tmp_path):
    import yaml

    m = _synthetic_manifest()
    m.pop("date_start", None)
    load_manifest(_write_manifest(tmp_path, yaml.safe_dump(m, allow_unicode=True)))
    del m["antenna"]["model"]
    with pytest.raises(ValueError, match="antenna.model is required"):
        load_manifest(_write_manifest(tmp_path, yaml.safe_dump(m, allow_unicode=True)))


def test_intake_instant_is_a_minute_before_the_install():
    from receivers.cli.onboard_station import intake_instant

    assert intake_instant("2026-12-10T14:34:11") == "2026-12-10T14:33:11"
    assert intake_instant("2026-12-10") == "2026-12-10T11:59:00"  # noon-promoted


def test_dry_run_shows_the_intake_and_writes_nothing(orchestrated, capsys):
    orchestrated.look.devices.clear()
    assert orchestrated.go(apply=False) == 0
    assert orchestrated.calls == []
    out = capsys.readouterr().out
    assert "antenna warehouse intake" in out and "add-antenna --warehouse" in out


def test_apply_takes_in_then_installs(orchestrated):
    orchestrated.look.devices.clear()
    assert orchestrated.go(apply=True) == 0
    verbs = [a[:3] for _, a in orchestrated.calls]
    assert verbs.index(["add-antenna", "--warehouse", "B9 - Kjallari - Jörð"]) < (
        verbs.index(["move-device", "--subtype", "antenna"])
    )
    assert "antenna-intake" in orchestrated.journal().completed


def test_a_near_match_writes_nothing(orchestrated, capsys):
    orchestrated.look.near_hits["4108674"] = [(7, "gnss_receiver", "4108674 ")]
    for apply in (False, True):
        assert orchestrated.go(apply=apply) == 2
    assert orchestrated.calls == [] and orchestrated.journal() is None
    assert "Did you mean" in capsys.readouterr().err


def test_an_unreadable_tos_creates_nothing(orchestrated):
    """A failed lookup must not read as 'nothing exists, take everything in'."""
    orchestrated.look.fail = True
    assert orchestrated.go(apply=True) == 1
    assert orchestrated.calls == []


def test_resume_after_an_intake_keeps_the_intake_done(orchestrated):
    """The intake ran, then the install failed: the unit is in TOS now, and
    the resume must neither re-take it in nor call its step drifted."""
    look = orchestrated.look
    look.devices.clear()
    orchestrated.state["fail_at"] = (
        5  # station, rx intake, rx install, ant intake, ANT INSTALL
    )
    assert orchestrated.go(apply=True) == 1
    assert orchestrated.calls[-1][1][:3] == ["move-device", "--subtype", "antenna"]
    # What the intake wrote is now in TOS.
    look.devices[("gnss_receiver", "4108674")] = _entity(7)
    look.install("gnss_receiver", "4108674", 7)
    look.devices[("antenna", "0015")] = _entity(100, model="SEPVC6150L")
    look.devices[("radome", "A0390")] = _entity(101, model="SCIS")
    look.gps["GRNV"] = 500
    look.names[500] = "Grenivík"
    orchestrated.state["fail_at"] = None
    n = len(orchestrated.calls)
    assert orchestrated.go(apply=True, resume=True) == 0
    rerun = [a[0] for _, a in orchestrated.calls[n:]]
    assert "add-antenna" not in rerun and "add-receiver" not in rerun
    assert orchestrated.journal().complete


def test_tos_lookup_near_keeps_spelling_variants_and_their_type():
    from receivers.cli import onboard_preflight as pf

    look = pf.TosLookup.__new__(pf.TosLookup)
    hits = [
        {"code": "serial_number", "value_varchar": "SN 0015", "id_lvl_three": 9},
        {"code": "serial_number", "value_varchar": "0015", "id_lvl_three": 100},
        {"code": "serial_number", "value_varchar": "0016", "id_lvl_three": 11},
        {"code": "name", "value_varchar": "0015", "id_lvl_three": 12},
    ]
    subtypes = {9: "antenna", 100: "radome"}

    terms = []

    class W:
        def _request(self, method, endpoint, **k):
            if method == "POST":
                assert endpoint == "/basic_search/"
                terms.append(k["data"]["search_term"])
                return hits
            return {"code_entity_subtype": subtypes[int(endpoint.split("/")[2])]}

    look._w = W()
    assert look.near("0015") == [(9, "antenna", "SN 0015"), (100, "radome", "0015")]
    # Asked with the raw AND the canonical spelling (the index's ranking of
    # leading-zero / SN variants is undocumented); hits de-duplicated.
    assert terms == ["0015", "15"]


def test_tos_lookup_near_turns_a_failed_search_into_unavailable():
    from receivers.cli import onboard_preflight as pf

    look = pf.TosLookup.__new__(pf.TosLookup)

    class Boom:
        def _request(self, *a, **k):
            raise ConnectionError("no route to host")

    look._w = Boom()
    with pytest.raises(pf.PreflightUnavailableError):
        look.near("0015")


def test_resume_after_a_failed_synthetic_antenna_install_does_not_recreate_it(
    orchestrated,
):
    """add-antenna --station created + joined the synthetic antenna, then died.
    Its serial cannot be searched for, so the resume asks the station for an
    open antenna — re-running would hit add-antenna's one-open-antenna guard."""
    o = orchestrated
    o.state["manifest"] = _synthetic_manifest()
    o.state["manifest"]["date_start"] = START
    o.state["fail_at"] = 4  # station, rx intake, rx install, ANTENNA (add-antenna)
    assert o.go(apply=True) == 1
    assert o.calls[-1][1][:3] == ["add-antenna", "--station", "GRNV"]
    o.look.install("gnss_receiver", "4108674", 7)
    o.look.gps["GRNV"] = 500
    o.look.names[500] = "Grenivík"
    o.look.open_children[(500, "antenna")] = 321
    o.state["fail_at"] = None
    n = len(o.calls)
    assert o.go(apply=True, resume=True) == 0
    assert "add-antenna" not in [a[0] for _, a in o.calls[n:]]
    assert o.journal().complete


def test_resume_reruns_a_synthetic_antenna_that_never_joined(orchestrated):
    o = orchestrated
    o.state["manifest"] = _synthetic_manifest()
    o.state["manifest"]["date_start"] = START
    o.state["fail_at"] = 4
    assert o.go(apply=True) == 1
    o.look.install("gnss_receiver", "4108674", 7)
    o.look.gps["GRNV"] = 500
    o.look.names[500] = "Grenivík"
    o.state["fail_at"] = None
    n = len(o.calls)
    assert o.go(apply=True, resume=True) == 0
    assert [a[:2] for _, a in o.calls[n:]][0] == ["add-antenna", "--station"]


def test_a_device_registered_after_the_plan_stops_its_intake(orchestrated, monkeypatch):
    """The plan said 'absent'; by the time the intake runs, it is in TOS."""
    from receivers.cli import onboard_preflight as pf

    o = orchestrated
    o.look.devices.clear()

    real = pf.plan_intake

    def plan_then_register(*a, **k):
        out = real(*a, **k)
        o.look.devices[("antenna", "0015")] = _entity(100, model="SEPVC6150L")
        return out

    monkeypatch.setattr(pf, "plan_intake", plan_then_register)
    assert o.go(apply=True) == 2
    assert "add-antenna" not in [a[0] for _, a in o.calls]
    assert "antenna-intake" not in o.journal().completed
