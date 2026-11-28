"""Greenfield GNSS station onboarding orchestrator.

``receivers cfg onboard-station`` collapses the full greenfield onboarding
sequence into one manifest-driven command so a technician (or CI) can stand up
a brand-new station without an agent in the loop:

    add-tos-station  →  site + station + stations.cfg section
    add-receiver     →  warehouse intake of the receiver
    move-device      →  install the receiver at the station
    move-device      →  install the warehouse antenna (+ its radome)
    add-monument     →  survey mark (steel quadripod, etc.)
    replace-modem    →  telemetry router (RutOS probe)
    replace-sim      →  SIM / IP (RutOS probe)

Every step is an existing, deterministic ``receivers cfg`` verb; this module
only supplies the ordering, the shared install date, the 4-char-code clash
check, and the stop-on-failure / dry-run discipline. It does not reimplement
any TOS write — it delegates through the real sub-parser so each verb keeps its
own guards, defaults, and audit behaviour.

The only inputs a human must supply are things that cannot be probed:
the 4-char code + station name, surveyed coordinates (optional — the receiver's
PVT fix is the fallback), the monument height, and which warehouse antenna to
install. Everything else is read from the receiver (identity/uptime/PVT) or the
router (model/serial/SIM).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

REQUIRED_KEYS = ("station_id", "name")
TOP_LEVEL_KEYS = (
    "station_id",
    "name",
    "site_name",
    "date_start",
    "date_from_uptime",
    "lat",
    "lon",
    "height",
    "continuity",
    "operational_class",
    "in_network_epos",
    "receiver",
    "antenna",
    "monument",
    "router",
    "port_forwards",
    "acquisition_mode",
    "participants",
    "regional_area",
    "station_plate",
)
RECEIVER_KEYS = ("probe", "type", "control_port", "lan_ip", "in_tos")
ANTENNA_KEYS = ("serial", "model", "radome", "radome_serial", "antenna_height")
MONUMENT_KEYS = ("height", "model", "serial")
ROUTER_KEYS = ("probe", "discover_phone_via")

#: Standard WAN→LAN forwards a PolaRX5 needs through its Teltonika router.
STANDARD_PORT_FORWARDS = ("control", "ftp", "http")

MANIFEST_EXAMPLE = """\
# Grenivík greenfield onboarding manifest
station_id: GRNV          # 4-char RINEX marker (clash-checked against station.info)
name: Grenivík            # station + land-site name
# site_name: Grenivík     # optional, when the land site already exists under another name
# date_start: 2026-11-24  # optional; else receiver uptime (date_from_uptime), else today
# date_from_uptime: true  # derive install instant = now - receiver uptime (precise)
# lat: 65.958             # optional surveyed coordinates (decimal degrees)
# lon: -18.130            #   (fallback: receiver PVT fix — metre-level, provisional)
# height: 45.2
# continuity: continuous
# operational_class: B
# in_network_epos: nei

receiver:
  probe: 10.4.1.250       # IP/hostname reaching the receiver's SBF control port
  type: PolaRX5           # optional (default)
  control_port: 28784     # optional (default)
  lan_ip: 192.168.100.60  # receiver LAN IP behind the router (port-forward dest)
  # in_tos: true          # receiver already bench-registered in the warehouse → skip add-receiver

# port_forwards: [control, ftp, http]   # optional; default is all three (assumed if absent)

antenna:
  serial: "0015"          # warehouse-registered antenna serial (required for the install)
  model: SEPVC6150L
  radome: SCIS
  radome_serial: A0390
  antenna_height: 0.0083  # ARP height (optional; 0.0 if omitted)

monument:
  height: 1.20            # mark -> ARP (omit to skip the monument step with a warning)
  model: GPS stál-fjórfótur   # e.g. 'GPS stál-fjórfótur' (steel quadripod)

router:
  probe: 10.4.1.250       # router IP for RutOS probe (modem + SIM); omit to skip
  # discover_phone_via: VFLS   # optional: discover the SIM's MSISDN via another station's inbox

# acquisition_mode: download   # optional (download | stream)
# participants: bgo@vedur.is  # optional; vitjun participant(s), default bgo@vedur.is
# regional_area: north        # optional; station_areas.yaml area for the Grafana map
# station_plate: NOAM         # optional; tectonic plate (NOAM|EURA) for yang's station-plate
"""


def _section_errors(
    section: Dict[str, Any], allowed: Tuple[str, ...], label: str
) -> List[str]:
    unknown = sorted(set(section) - set(allowed))
    if unknown:
        return [f"{label}: unknown key(s) {', '.join(unknown)}"]
    return []


def load_manifest(path: str) -> Dict[str, Any]:
    """Load and validate the onboarding manifest YAML.

    Returns the manifest as a dict, or raises :class:`ValueError` with a
    human-readable list of problems.
    """
    import yaml  # type: ignore[import-untyped]

    p = Path(path).expanduser()
    if not p.exists():
        raise ValueError(f"manifest not found: {p}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — surface YAML errors equally
        raise ValueError(f"failed to parse manifest YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("manifest must be a YAML mapping")

    errors: List[str] = []
    unknown_top = sorted(set(data) - set(TOP_LEVEL_KEYS))
    if unknown_top:
        errors.append(f"unknown top-level key(s): {', '.join(unknown_top)}")
    for key in REQUIRED_KEYS:
        if not data.get(key):
            errors.append(f"missing required key: {key}")
    sid = str(data.get("station_id", "")).strip().upper()
    if sid and (len(sid) != 4 or not sid.isalnum()):
        errors.append(f"station_id must be a 4-char alphanumeric marker, got {sid!r}")

    for key, allowed, label in (
        ("receiver", RECEIVER_KEYS, "receiver"),
        ("antenna", ANTENNA_KEYS, "antenna"),
        ("monument", MONUMENT_KEYS, "monument"),
        ("router", ROUTER_KEYS, "router"),
    ):
        section = data.get(key)
        if section is None:
            continue
        if not isinstance(section, dict):
            errors.append(f"{key} must be a mapping")
            continue
        errors.extend(_section_errors(section, allowed, key))

    if errors:
        raise ValueError("manifest validation failed:\n  - " + "\n  - ".join(errors))
    return data


# ---------------------------------------------------------------------------
# 4-char-code clash check (the processing chain, not TOS)
# ---------------------------------------------------------------------------


def _station_info_candidates() -> List[Path]:
    """Candidate GAMIT ``station.info`` files, most authoritative first.

    TOS does not know about GAMIT/IGS processing codes, so a clash here is
    invisible to ``add-tos-station`` — this check is the only guard against
    minting a 4-char code that collides with a campaign/IGS site.
    """
    candidates = []
    env = __import__("os").environ.get("GPS_GAMIT_STATION_INFO")
    if env:
        candidates.append(Path(env).expanduser())
    candidates.extend(
        [
            Path("/mnt_data/gps_database/GAMIT/station.info.sopac.apr05"),
            Path.home()
            / "git"
            / "gps-config-data"
            / "gamit"
            / "station.info.sopac.apr05",
        ]
    )
    return candidates


def clash_check(station_id: str) -> List[str]:
    """Return a list of ``"<source>: <code> = <name>"`` clash descriptions.

    Checks three namespaces, in order of authoritativeness:

    1. the GAMIT ``station.info`` (local, offline) — campaign + IGS processing codes;
    2. TOS — the Icelandic station database (marker namespace, incl. non-GPS stations);
    3. the IGS global site-log directory — the worldwide 4-char / DOMES namespace.

    An empty list means no known collision was found. The TOS and IGS checks are
    network-backed and best-effort: an unreachable service degrades to an empty
    result rather than failing the check, so this must never be the ONLY guard
    (``tos station add`` still enforces marker uniqueness at write time).
    """
    hits: List[str] = _station_info_clash(station_id)
    hits.extend(_tos_marker_clash(station_id))
    hits.extend(_igs_global_clash(station_id))
    return hits


def _station_info_clash(station_id: str) -> List[str]:
    """GAMIT ``station.info`` clash scan (local, deterministic)."""
    hits: List[str] = []
    sid = station_id.upper()
    seen = set()
    for path in _station_info_candidates():
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            tokens = line.split()
            if not tokens or not tokens[0][:1].isalpha():
                continue
            code = tokens[0].upper()
            if code == sid:
                name = tokens[1] if len(tokens) > 1 else "?"
                key = (str(path), name)
                if key not in seen:
                    seen.add(key)
                    hits.append(f"{path}: {sid} = {name}")
    return hits


def _tos_marker_clash(station_id: str) -> List[str]:
    """TOS (Icelandic) marker clash — best-effort, network-backed.

    Uses ``tos station show`` because that is the same read path
    ``tos station add`` guards against a duplicate marker on. A found station
    (any subtype — meteorological, SIL, GPS alike) is a clash in the shared
    marker namespace.
    """
    import io
    import json as _json
    from contextlib import redirect_stderr, redirect_stdout

    from tostools.tos import main as tos_main

    sid = station_id.upper()
    buf = io.StringIO()
    err = io.StringIO()
    try:
        with redirect_stdout(buf), redirect_stderr(err):
            rc = tos_main(["station", "show", sid, "--json"])
    except SystemExit:
        return []
    except Exception:  # noqa: BLE001 — best-effort, degrades to empty
        return []
    if rc != 0:
        return []
    try:
        data = _json.loads(buf.getvalue())
    except ValueError:
        return []
    name = data.get("name") or "?"
    subtype = data.get("subtype") or "unknown"
    return [
        f"TOS: {sid} = {name} ({subtype}) — marker already in the Icelandic database"
    ]


def _igs_global_clash(station_id: str) -> List[str]:
    """IGS global site-log directory clash — best-effort, network-backed.

    The IGS site-log filename is ``<cccc>00<ccc>_<date>.log`` (4-char code,
    then the country code), so a code that has ever held a DOMES number shows up
    as ``<cccc>00`` in the directory listing. Absence here is not proof of a
    free code (the list is updated asynchronously), so treat it as advisory.
    """
    import urllib.request

    sid = station_id.upper()
    try:
        req = urllib.request.Request(
            "https://files.igs.org/pub/station/log/",
            headers={"User-Agent": "receivers/onboard-station/1.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            listing = resp.read().decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001 — best-effort, degrades to empty
        return []
    if sid.lower() + "00" in listing.lower():
        return [
            f"IGS: {sid} present in the global IGS site-log directory (4-char/DOMES namespace)"
        ]
    return []


# ---------------------------------------------------------------------------
# Probe + date derivation
# ---------------------------------------------------------------------------


def _probe_identity(host: str, port: Optional[int], rtype: str) -> Optional[Any]:
    """Probe the receiver for identity (serial/model/firmware). Never raises."""
    from receivers.cfg.device_probe import probe_receiver

    probe_type = (rtype or "polarx5").lower()
    try:
        return probe_receiver(
            host, port, probe_type=probe_type, station_id_hint="ONBOARD", timeout=10
        )
    except Exception:  # noqa: BLE001 — reachability is reported by the caller
        return None


def _uptime_seconds(host: str, port: int) -> Optional[int]:
    """Best-effort receiver uptime (seconds) from SBF block 4014. Never raises."""
    try:
        import struct

        from ..config.receivers_config import get_receivers_config
        from ..septentrio.tcp_client import PolaRX5TCPClient

        cfg = get_receivers_config().get_receiver_config("polarx5")
        client = PolaRX5TCPClient(
            host,
            "ONBOARD",
            port,
            timeout=8,
            username=cfg.get("tcp_username"),
            password=cfg.get("tcp_password"),
            firmware_version="5.7.0",
        )
        if not client.connect():
            return None
        try:
            block = client.request_sbf_block("ReceiverStatus", 4014)
            if block and len(block) >= 32:
                return int(struct.unpack_from("<I", block, 16)[0])
        finally:
            client.disconnect()
    except Exception:  # noqa: BLE001 — uptime is optional, date falls back
        return None
    return None


def _probe_position(host: str, port: int) -> Optional[Tuple[float, float, float]]:
    """Receiver static position (lat, lon, height) via ``getStaticPosGeodetic``.

    The live PVTGeodetic SBF block (4007) is empty until the receiver holds a
    position fix; the web UI's coordinates come from the STATIC position, which
    ``getStaticPosGeodetic`` returns as plain ASCII (no SBF decode). Never raises.
    """
    try:
        from ..config.receivers_config import get_receivers_config
        from ..septentrio.tcp_client import PolaRX5TCPClient

        cfg = get_receivers_config().get_receiver_config("polarx5")
        client = PolaRX5TCPClient(
            host,
            "ONBOARD",
            port,
            timeout=8,
            username=cfg.get("tcp_username"),
            password=cfg.get("tcp_password"),
            firmware_version="5.7.0",
        )
        if not client.connect():
            return None
        try:
            resp = client.send_command("getStaticPosGeodetic", wait_time=0.8)
        finally:
            client.disconnect()
        for line in resp.splitlines():
            if line.strip().startswith("StaticPosGeodetic"):
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 5:
                    return (float(parts[2]), float(parts[3]), float(parts[4]))
    except Exception:  # noqa: BLE001 — position is optional, coords fall back
        return None
    return None


def derive_start_time(
    date_start: Optional[str], from_uptime: bool, uptime_s: Optional[int]
) -> Tuple[str, str]:
    """Resolve the install instant and a note describing its provenance.

    Returns ``(date_string, provenance)``. A full ISO datetime is returned
    whenever we can be precise (explicit ``date_start`` or uptime); otherwise a
    bare ``YYYY-MM-DD`` (noon-promoted downstream, matching the other verbs).
    """
    if date_start:
        return date_start, "manifest date_start"
    if from_uptime and uptime_s:
        instant = datetime.now(UTC) - timedelta(seconds=uptime_s)
        return instant.strftime(
            "%Y-%m-%dT%H:%M:%S"
        ), f"receiver uptime ({uptime_s}s ago)"
    if from_uptime:
        return datetime.now(UTC).strftime("%Y-%m-%d"), "today (uptime unavailable)"
    return datetime.now(UTC).strftime("%Y-%m-%d"), "today"


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


class Step:
    """One onboarding step: a title and the argv that runs it (apply mode)."""

    def __init__(self, title: str, argv: List[str], note: str = ""):
        self.title = title
        self.argv = argv
        self.note = note


def build_plan(m: Dict[str, Any], serial: str, start: str, dry_run: bool) -> List[Step]:
    """Build the ordered step list from the manifest + probed serial."""
    sid = m["station_id"].upper()
    rx = m.get("receiver") or {}
    rx_probe = rx.get("probe")
    rx_type = rx.get("type") or "PolaRX5"
    rx_port = rx.get("control_port")
    ant = m.get("antenna") or {}
    mon = m.get("monument") or {}
    router = m.get("router") or {}
    participants = m.get("participants") or "bgo@vedur.is"

    steps: List[Step] = []
    no_dry = [] if dry_run else ["--no-dry-run"]

    # 1. Site + station + cfg
    argv = [
        "add-tos-station",
        sid,
        "--name",
        m["name"],
        "--date-start",
        start,
    ]
    if rx_probe:
        argv += ["--probe", str(rx_probe)]
        if rx_port:
            argv += ["--control-port", str(rx_port)]
        argv += ["--receiver-type", rx_type]
    for flag, key in (("--lat", "lat"), ("--lon", "lon"), ("--height", "height")):
        if m.get(key) is not None:
            argv += [flag, str(m[key])]
    if m.get("site_name"):
        argv += ["--site-name", m["site_name"]]
    if m.get("continuity"):
        argv += ["--continuity", m["continuity"]]
    if m.get("operational_class"):
        argv += ["--operational-class", m["operational_class"]]
    if m.get("in_network_epos"):
        argv += ["--in-network-epos", m["in_network_epos"]]
    argv += no_dry
    steps.append(Step("station + site + stations.cfg", argv))

    # 2. Receiver warehouse intake (skip when the box is already in TOS, e.g.
    #    a bench-intake spare — ``in_tos: true``).
    if rx.get("in_tos"):
        steps.append(
            Step(
                "receiver warehouse intake",
                [],
                "skipped: receiver.in_tos (already registered)",
            )
        )
    elif rx_probe:
        argv = [
            "add-receiver",
            "--probe",
            str(rx_probe),
            "--probe-type",
            rx_type.lower(),
        ]
        if m.get("date_start") or start:
            argv += ["--date-start", start]
        argv += no_dry
        steps.append(Step("receiver warehouse intake", argv))
    else:
        steps.append(
            Step("receiver warehouse intake", [], "skipped: receiver.probe missing")
        )

    # 3. Receiver install (move warehouse → station)
    if serial and rx_probe:
        argv = [
            "move-device",
            "--subtype",
            "gnss_receiver",
            "--serial",
            serial,
            "--to",
            sid,
            "--date",
            start,
            "--participants",
            participants,
        ] + no_dry
        steps.append(Step("receiver install", argv))
    else:
        steps.append(Step("receiver install", [], "skipped: no probed serial"))

    # 4. Antenna (+ radome) install from warehouse
    if ant.get("serial"):
        argv = [
            "move-device",
            "--subtype",
            "antenna",
            "--serial",
            str(ant["serial"]),
            "--to",
            sid,
            "--date",
            start,
        ]
        if ant.get("antenna_height") is not None:
            argv += ["--antenna-height", str(ant["antenna_height"])]
        argv += ["--participants", participants]
        argv += no_dry
        radome = ant.get("radome")
        steps.append(
            Step(
                "antenna install",
                argv,
                f"model={ant.get('model') or '?'}"
                + (
                    f", radome={radome} ({ant.get('radome_serial')})"
                    if radome and radome.upper() != "NONE"
                    else ", no radome"
                ),
            )
        )
    else:
        steps.append(Step("antenna install", [], "skipped: antenna.serial missing"))

    # 5. Monument
    if mon.get("height") is not None:
        argv = [
            "add-monument",
            "--station",
            sid,
            "--height",
            str(mon["height"]),
            "--date-start",
            start,
        ]
        if mon.get("model"):
            argv += ["--model", mon["model"]]
        argv += no_dry
        steps.append(Step("monument", argv))
    else:
        steps.append(Step("monument", [], "skipped: monument.height missing"))

    # 6. Router / modem
    if router.get("probe"):
        argv = [
            "replace-modem",
            "--station",
            sid,
            "--probe",
            str(router["probe"]),
            "--date",
            start,
            "--participants",
            participants,
        ] + no_dry
        steps.append(Step("router (modem)", argv))
    else:
        steps.append(Step("router (modem)", [], "skipped: router.probe missing"))

    # 7. SIM (MSISDN discovered via another station's inbox when configured)
    if router.get("probe"):
        argv = [
            "replace-sim",
            "--station",
            sid,
            "--probe",
            str(router["probe"]),
        ]
        if router.get("discover_phone_via"):
            argv += [
                "--discover-phone",
                "--discover-phone-via",
                str(router["discover_phone_via"]),
            ]
        argv += ["--date", start, "--participants", participants] + no_dry
        steps.append(Step("SIM", argv))
    else:
        steps.append(Step("SIM", [], "skipped: router.probe missing"))

    return steps


def _port_forward_step(m: Dict[str, Any], dry_run: bool) -> Optional[Step]:
    """Build the ``ensure-port-forwards`` pre-step, or None when not applicable.

    The standard forwards (control/ftp/http) are assumed when the manifest does
    not list ``port_forwards``; ``ensure-port-forwards`` is additive-only, so it
    creates exactly what is missing and never touches existing rules.
    """
    rx = m.get("receiver") or {}
    router = m.get("router") or {}
    lan_ip = rx.get("lan_ip")
    if not router.get("probe") or not lan_ip:
        return None
    ports = m.get("port_forwards") or list(STANDARD_PORT_FORWARDS)
    argv = [
        "ensure-port-forwards",
        "--host",
        str(router["probe"]),
        "--dest-ip",
        str(lan_ip),
        "--ports",
    ] + list(ports)
    if not dry_run:
        argv += ["--no-dry-run"]
    return Step(
        "port forwards (ensure)",
        argv,
        f"standard forwards ({', '.join(ports)}) → {lan_ip}",
    )


def _ecef_xyz(m: Dict[str, Any]) -> Optional[Tuple[float, float, float]]:
    """WGS84 geodetic (manifest lat/lon/height) → ECEF XYZ metres.

    Shared by the okada lfile. and yang station_coord.xyz entries — both carry
    the same a-priori ECEF. Returns None when the manifest has no complete
    coordinate set.
    """
    lat = m.get("lat")
    lon = m.get("lon")
    height = m.get("height")
    if lat is None or lon is None or height is None:
        return None
    import math

    a = 6378137.0
    e2 = 0.00669437999014
    latr, lonr = math.radians(float(lat)), math.radians(float(lon))
    n = a / math.sqrt(1 - e2 * math.sin(latr) ** 2)
    x = (n + float(height)) * math.cos(latr) * math.cos(lonr)
    y = (n + float(height)) * math.cos(latr) * math.sin(lonr)
    z = (n * (1 - e2) + float(height)) * math.sin(latr)
    return x, y, z


def _okada_gamit_notes(m: Dict[str, Any], sid: str) -> List[str]:
    """Compute the okada GAMIT analysis-lane entries (lfile./list_ice4/list_imo).

    ``tosGPS syncMeta`` writes station.info but NOT these three; a new station
    needs an idempotent append on okada (as gpsops) to enter the GLOBK analysis
    lane. The lfile. apriori is ECEF XYZ (from lat/lon/height) + a GLOBK
    TimetoYearf epoch; velocities are placeholders (``NEED TO UPDATE``).
    """
    ecef = _ecef_xyz(m)
    if ecef is None:
        return ["(okada lfile./list_ice4/list_imo: skip — no coordinates)"]
    x, y, z = ecef
    from datetime import datetime

    from gtimes.timefunc import TimetoYearf

    ds = m.get("date_start")
    if ds and "T" in str(ds):
        d = datetime.fromisoformat(str(ds))
        yr, mo, day = d.year, d.month, d.day
    else:
        now = datetime.now(UTC)
        yr, mo, day = now.year, now.month, now.day
    epoch = TimetoYearf(yr, mo, day)

    lf = (
        f" {sid.upper()}_GPS {x:12.4f}  {y:12.4f}  {z:12.4f}   "
        f"0.00000  0.00000  0.00000  {epoch:.4f} NEED TO UPDATE"
    )
    return [
        "okada GAMIT analysis lane (idempotent append as gpsops@okada):",
        f"  /D/DATABASE/GAMIT/lfile.    += {lf}",
        f"  /D/DATABASE/CAMP/list_ice4  += {sid.lower()}",
        f"  /D/WEEKS/list_imo           += {sid.lower()}",
    ]


def _yang_notes(m: Dict[str, Any], sid: str) -> List[str]:
    """Compute the yang plotting-lane entries (station_coord.xyz + station-plate).

    The yang host (gps_plot-yang) plots a station only once it is in
    station_coord.xyz (a-priori ECEF) and station-plate. ECEF is deterministic
    from the manifest coordinates; the plate is a geography decision supplied
    via the ``station_plate`` manifest field (NOAM | EURA | …).
    """
    ecef = _ecef_xyz(m)
    if ecef is None:
        return ["(yang station_coord.xyz/station-plate: skip — no coordinates)"]
    x, y, z = ecef
    notes = [
        "yang plotting lane (append to gps-config-data, commit+push):",
        f"  station_coord.xyz  +=  {x:.4f}  {y:.4f}  {z:.4f}  {sid.upper()}",
    ]
    plate = m.get("station_plate")
    if plate:
        notes.append(f"  station-plate      +=  {sid.upper()}\t{plate}")
    else:
        notes.append(
            f"  station-plate      +=  {sid.upper()}\t"
            "<set station_plate in the manifest (NOAM|EURA)>"
        )
    return notes


def _post_onboarding_notes(m: Dict[str, Any], sid: str) -> List[str]:
    """Cross-tool steps that finish a greenfield install, printed as a checklist.

    These are deliberately NOT auto-run by the orchestrator: they span three
    tools and two hosts (``rec-config`` on the receiver, ``db seed`` on the
    Grafana DB, ``tosGPS syncMeta`` on the GAMIT metadata, and the okada GAMIT
    analysis lane) and several are fleet-wide operations. A human runs them
    after the TOS sequence lands.
    """
    notes = [
        # Materialise [SID] into the gps-config-data repo (the local copy
        # add-tos-station writes is overwritten by the sync timer).
        f"receivers cfg add-station {sid} --global --push  "
        "— materialise [SID] into gps-config-data",
        # Receiver marker: TEST → the settled 4-char code (setMarkerParameters).
        f"receivers rec-config {sid} --push <config with 'setMarkerParameters, \"{sid}\"'> "
        "— set the receiver marker name from TEST to the station code",
        # Grafana station table/map/areas: stations.cfg + station_areas.yaml.
        "receivers db seed --only stations ; receivers db seed --only coordinates ; "
        "receivers db seed --only areas  — Grafana (station/coords/area membership)",
        # GAMIT analysis lane: regenerate station.info from TOS into the repo.
        f"tosGPS syncMeta {sid} --update --type gamit-station-info "
        "--write-repo --push --non-interactive  — GAMIT station.info",
    ]
    if m.get("regional_area"):
        notes.append(
            f"station_areas.yaml: add {sid} to "
            f"regional_areas.{m['regional_area']}.stations (gps-config-data), "
            "commit+push, then receivers db seed --only areas  "
            "— Grafana map area membership"
        )
    notes += _okada_gamit_notes(m, sid)
    notes += _yang_notes(m, sid)
    return notes


# ---------------------------------------------------------------------------
# Sub-verb delegation
# ---------------------------------------------------------------------------


def _build_cfg_parser() -> argparse.ArgumentParser:
    """Build a standalone ``cfg`` parser reusing the real registration code."""
    from .cfg import create_cfg_parser

    parent = argparse.ArgumentParser(add_help=False)
    subparsers = parent.add_subparsers(dest="command")
    create_cfg_parser(subparsers)
    return parent


def _run_cfg_subverb(parser: argparse.ArgumentParser, argv: List[str]) -> int:
    """Parse ``argv`` as a cfg sub-verb and run it. Returns the verb's exit code."""
    from .cfg import handle_cfg_command

    try:
        args = parser.parse_args(["cfg"] + list(argv))
    except SystemExit as exc:  # argparse bailed on a value we built
        return int(exc.code or 2)
    return handle_cfg_command(args)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def onboard_station(args: argparse.Namespace) -> int:
    """Run ``cfg onboard-station``. ``args`` comes from the registered parser."""
    dry_run = not args.no_dry_run
    want_json = bool(getattr(args, "json", False))

    def say(*parts: Any) -> None:
        if not want_json:
            print(*parts)

    def warn(*parts: Any) -> None:
        print(*parts, file=sys.stderr)

    # ---- Load + validate the manifest -----------------------------------
    try:
        m = load_manifest(args.manifest)
    except ValueError as exc:
        warn(f"❌ {exc}")
        return 2

    sid = m["station_id"].upper()

    # ---- Clash check (before anything writes) ---------------------------
    clashes = clash_check(sid)
    if clashes:
        warn(f"❌ 4-char code {sid} clashes with an existing GAMIT/IGS code:")
        for c in clashes:
            warn(f"   {c}")
        warn("   Pick a different station_id. Nothing was written.")
        return 2

    # ---- Port-forward pre-flight ---------------------------------------
    # The receiver probe reaches the box through the router's forwarded
    # control port, so in apply mode the forwards must exist first.
    # ensure-port-forwards is additive-only (never edits existing rules), so
    # it is safe to run whenever a router + receiver LAN IP are given.
    pf_step = _port_forward_step(m, dry_run)
    parser: Optional[argparse.ArgumentParser] = None
    if not dry_run and pf_step:
        parser = _build_cfg_parser()
        say(f"\n{'─' * 60}\n[pre-flight] {pf_step.title}\n{'─' * 60}")
        rc = _run_cfg_subverb(parser, pf_step.argv)
        if rc != 0:
            warn(f"❌ port-forward pre-flight failed with exit {rc} — stopping.")
            return rc

    # ---- Probe the receiver once ----------------------------------------
    rx = m.get("receiver") or {}
    rx_probe = rx.get("probe")
    rx_type = rx.get("type") or "PolaRX5"
    rx_port = rx.get("control_port")

    serial: Optional[str] = None
    uptime_s: Optional[int] = None
    identity = None
    if rx_probe:
        identity = _probe_identity(str(rx_probe), rx_port, rx_type)
        if identity is None:
            warn(
                f"⚠️  receiver unreachable at {rx_probe}:{rx_port or 28784} — "
                "cannot derive serial/uptime"
            )
            if not m.get("lat") or not m.get("lon") or not m.get("height"):
                warn(
                    "   No surveyed coordinates either — cannot continue in a useful way."
                )
                return 1
        else:
            serial = identity.serial
            say(
                f"↳ receiver: serial={identity.serial} model={identity.model_raw} "
                f"fw={identity.firmware_version}"
            )
            uptime_s = _uptime_seconds(str(rx_probe), int(rx_port or 28784))
            if not (m.get("lat") and m.get("lon") and m.get("height")):
                pos = _probe_position(str(rx_probe), int(rx_port or 28784))
                if pos:
                    m["lat"], m["lon"], m["height"] = pos
                    say(
                        f"↳ position (static): lat={pos[0]:.9f} "
                        f"lon={pos[1]:.9f} height={pos[2]:.4f}"
                    )

    # ---- Resolve the install instant ------------------------------------
    start, provenance = derive_start_time(
        m.get("date_start"), bool(m.get("date_from_uptime")), uptime_s
    )
    say(f"↳ install instant: {start}  ({provenance})")

    # ---- Warnings for things the manifest left out ----------------------
    ant = m.get("antenna") or {}
    mon = m.get("monument") or {}
    if not ant.get("serial"):
        warn("⚠️  antenna.serial missing — antenna install step will be skipped")
    if mon.get("height") is None:
        warn("⚠️  monument.height missing — monument step will be skipped")
    if not (m.get("lat") and m.get("lon") and m.get("height")):
        warn(
            "⚠️  no surveyed coordinates — using receiver PVT fix (metre-level, provisional)"
        )

    # ---- Build the plan --------------------------------------------------
    plan = build_plan(m, serial or "", start, dry_run)
    if dry_run and pf_step:
        plan = [pf_step] + plan

    say(
        f"\n{'Onboarding plan for ' + sid + ':' if dry_run else 'Executing onboarding for ' + sid + ':'}"
    )
    for i, step in enumerate(plan, 1):
        if not step.argv:
            say(f"  {i:2}. {step.title} — {step.note or 'SKIPPED'}")
        else:
            say(f"  {i:2}. {step.title}")
            if step.note:
                say(f"        {step.note}")
            if dry_run:
                say(f"        → receivers cfg {' '.join(step.argv)}")

    if dry_run:
        say(
            "\n(dry run — no TOS or stations.cfg writes. Re-run with --no-dry-run to apply.)"
        )
        say("\nPost-onboarding (cross-tool) steps:")
        for note in _post_onboarding_notes(m, sid):
            say(f"   • {note}")
        return 0

    # ---- Apply: run each step, stop on first failure --------------------
    if parser is None:
        parser = _build_cfg_parser()
    for i, step in enumerate(plan, 1):
        if not step.argv:
            say(
                f"\n[{i}/{len(plan)}] {step.title} — skipped ({step.note or 'no input'})"
            )
            continue
        say(f"\n{'─' * 60}\n[{i}/{len(plan)}] {step.title}\n{'─' * 60}")
        rc = _run_cfg_subverb(parser, step.argv)
        if rc != 0:
            warn(f"❌ step {i} ({step.title}) failed with exit {rc} — stopping.")
            warn(
                "   Nothing further was run. Fix the failure, then re-run; earlier "
                "steps are idempotent (guarded against double-create)."
            )
            return rc

    say(
        f"\n✅ onboarding sequence complete for {sid}. Verify with: receivers cfg history {sid}"
    )
    say("\nPost-onboarding (cross-tool) steps:")
    for note in _post_onboarding_notes(m, sid):
        say(f"   • {note}")
    return 0
