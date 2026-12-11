"""Greenfield GNSS station onboarding orchestrator.

``receivers cfg onboard-station`` collapses the full greenfield onboarding
sequence into one manifest-driven command so a technician (or CI) can stand up
a brand-new station without an agent in the loop:

    add-tos-station  →  site + station + stations.cfg section
    add-receiver     →  warehouse intake of the receiver (if TOS lacks its serial)
    move-device      →  install the receiver at the station
    add-antenna      →  warehouse intake of the antenna (+ radome) if TOS lacks it
    move-device      →  install the warehouse antenna (+ its radome)
                        (unknown antenna serial: add-antenna --station instead,
                        with the synthetic antenna-<STID>-<date> serial)
    add-monument     →  survey mark (steel quadripod, etc.)
    replace-modem    →  telemetry router (RutOS probe)
    replace-sim      →  SIM / IP (RutOS probe)

Every step is an existing, deterministic ``receivers cfg`` verb; this module
only supplies the ordering, the shared install date, the 4-char-code clash
check, a fail-closed read-only TOS preflight (:mod:`.onboard_preflight`), the
resume journal (:mod:`.onboard_journal`), and the stop-on-failure / dry-run
discipline. It does not reimplement
any TOS write — it delegates through the real sub-parser so each verb keeps its
own guards, defaults, and audit behaviour.

The only inputs a human must supply are things that cannot be probed:
the 4-char code + station name, surveyed coordinates (optional — the receiver's
PVT fix is the fallback), the monument height, and the antenna's model and
serial. A device whose serial TOS does not hold is taken in automatically; one
whose serial only NEARLY matches a TOS unit stops the run instead (see
:func:`.onboard_preflight.plan_intake`). Everything else is read from the receiver (identity/uptime/PVT) or the
router (model/serial/SIM).
"""

from __future__ import annotations

import argparse
import shlex
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..septentrio.tcp_client import parse_elevation_mask  # noqa: F401 (re-export)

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
    "geology",
)
RECEIVER_KEYS = (
    "probe",
    "type",
    "control_port",
    "lan_ip",
    "in_tos",
    "elevation_cutoff",
)
ANTENNA_KEYS = (
    "serial",
    "model",
    "radome",
    "radome_serial",
    "antenna_height",
    "azimuth",
    "reference_point",
    "cable_type",
    "cable_length",
)
MONUMENT_KEYS = (
    "height",
    "model",
    "serial",
    "foundation_depth",
    "inscription",
    "marker_description",
)
ROUTER_KEYS = (
    "type",
    "probe",
    "discover_phone_via",
    "ip",
    "serial",
    "model",
    "iccid",
    "provider",
    "phone",
)
#: router.type values. ``teltonika`` (default when ``probe`` is given) reads
#: modem + SIM from RutOS; ``milesight`` takes them from the manifest (the
#: serial can be read from the router's API), since our Milesight client
#: cannot read the ICCID (SVHC 2026-12-10).
ROUTER_TYPES = ("teltonika", "milesight")
MILESIGHT_DEFAULT_MODEL = "Milesight UR32L"
GEOLOGY_KEYS = (
    "characteristic",
    "bedrock_type",
    "bedrock_condition",
    "near_fault_zones",
    "fracture_spacing",
)

#: Allowed values, from the TOS attribute descriptions (/admin_attribute_rows).
BEDROCK_TYPES = ("igneous", "metamorphic", "sedimentary")
BEDROCK_CONDITIONS = ("fresh", "jointed", "weathered")
#: TOS ``fracture_spacing`` enum (id 195) = the IGS site-log §1 vocabulary.
FRACTURE_SPACINGS = ("1-10 cm", "11-50 cm", "51-200 cm", "over 200 cm")

#: Manifest plate code → TOS ``tectonic_plate`` value. These are the exact
#: strings the site-log renderer maps to "NORTH AMERICAN" / "EURASIAN"; any
#: other spelling renders §2 as UNKNOWN (a new station is not in the legacy
#: station-plate fallback file either).
PLATE_NAMES = {"NOAM": "North America", "EURA": "Eurasia"}

#: Manifest fields that must be YAML strings. Unquoted, YAML 1.1 turns
#: ``serial: 0015`` into the int 13 (octal) — the wrong device would be
#: looked up — so a non-string is refused, never coerced.
_STRING_FIELDS: Tuple[Tuple[Optional[str], str], ...] = (
    (None, "station_id"),
    (None, "name"),
    (None, "site_name"),
    (None, "station_plate"),
    (None, "regional_area"),
    ("antenna", "serial"),
    ("antenna", "model"),
    ("antenna", "radome"),
    ("antenna", "radome_serial"),
    ("antenna", "reference_point"),
    ("antenna", "cable_type"),
    ("monument", "model"),
    ("monument", "serial"),
    ("monument", "inscription"),
    ("monument", "marker_description"),
    ("geology", "fracture_spacing"),
    ("geology", "characteristic"),
    ("geology", "bedrock_type"),
    ("geology", "bedrock_condition"),
    ("router", "discover_phone_via"),
    ("router", "type"),
    ("router", "probe"),
    ("router", "ip"),
    ("router", "serial"),
    ("router", "model"),
    ("router", "iccid"),
    ("router", "provider"),
    ("router", "phone"),
)
#: Manifest fields coerced to float (a bool is refused — YAML ``yes`` is True).
_FLOAT_FIELDS: Tuple[Tuple[Optional[str], str], ...] = (
    (None, "lat"),
    (None, "lon"),
    (None, "height"),
    ("antenna", "antenna_height"),
    ("antenna", "azimuth"),
    ("antenna", "cable_length"),
    ("receiver", "elevation_cutoff"),
    ("monument", "height"),
    ("monument", "foundation_depth"),
)
_DATE_RE = r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$"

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
  # (no in_tos flag needed: a serial TOS does not hold is taken in automatically)
  # elevation_cutoff: 0   # site log §3; default = read from a PolaRx5 (getElevationMask)

# port_forwards: [control, ftp, http]   # optional; default is all three (assumed if absent)

antenna:
  serial: "0015"          # taken in to the warehouse if TOS lacks it; omit when
                          # unknown → synthetic antenna-<STID>-<date> at the station
  model: SEPVC6150L       # required
  radome: SCIS
  radome_serial: A0390    # required with a known antenna serial; omit both → synthetic
  antenna_height: 0.0083  # ARP height (optional; 0.0 if omitted)
  # azimuth: 0.0          # site log §4 alignment from true N (default 0.0)
  # reference_point: BPA  # site log §4 ARP, only if warehouse intake did not set it
  # cable_type: LMR400    # site log §4 antenna cable (vendor & type)
  # cable_length: 30      # site log §4 antenna cable length (m)

monument:
  height: 1.20            # mark -> monument top (omit to skip the monument step with a warning)
  model: GPS stál-fjórfótur   # e.g. 'GPS stál-fjórfótur' (steel quadripod)
  # foundation_depth: 1.5     # site log §1 foundation depth (m)
  # inscription: "IMO GRNV"   # site log §1 marker inscription
  # marker_description: BRASS NAIL  # site log §1 (CHISELLED CROSS / DIVOT / BRASS NAIL …)

router:                   # Teltonika: modem + SIM probed over RutOS
  probe: 10.4.1.250       # router IP for RutOS probe (modem + SIM); omit to skip
  # discover_phone_via: VFLS   # optional: discover the SIM's MSISDN via another station's inbox
# router:                 # Milesight: modem + SIM from the manifest
#   type: milesight
#   ip: 10.6.2.12           # router IP (the receiver probe usually goes through it too)
#   # serial: "6224E2844118"  # optional: read from the router's API when omitted
#   iccid: "89354010260601230041"   # web UI Status → Cellular (QUOTE it)
#   provider: Síminn
#   # model: Milesight UR32L   # default

# acquisition_mode: download   # optional (download | stream)
# participants: [bgo@vedur.is, jbf@vedur.is]  # optional; vitjun participants (list or comma string), default bgo@vedur.is
# regional_area: north        # optional; station_areas.yaml area for the Grafana map
# station_plate: NOAM         # tectonic plate (NOAM|EURA): TOS tectonic_plate (site log §2)
#                              #   + yang's station-plate; omitted → site log says UNKNOWN

# Site-log §1 geology — omitted keys fall back to TOS catalog defaults
# (bedrock / igneous / weathered / near faults yes), published as fact.
# geology:
#   characteristic: bedrock        # bedrock | clay | gravel | sand | …
#   bedrock_type: igneous          # igneous | metamorphic | sedimentary
#   bedrock_condition: jointed     # fresh | jointed | weathered
#   near_fault_zones: true         # true | false
#   fracture_spacing: 51-200 cm    # 1-10 cm | 11-50 cm | 51-200 cm | over 200 cm

# No IERS DOMES key: a new station has none. MARKER NUMBER / site-log §1
# stay blank until IERS assigns one (then `cfg sync-from-tos --only
# rinex_marker_number`). Never fill it with the 4-char code.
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
    import yaml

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
        ("geology", GEOLOGY_KEYS, "geology"),
    ):
        section = data.get(key)
        if section is None:
            continue
        if not isinstance(section, dict):
            errors.append(f"{key} must be a mapping")
            continue
        errors.extend(_section_errors(section, allowed, key))

    if not errors:
        errors.extend(_type_errors(data))
    if not errors:
        errors.extend(_site_log_errors(data))

    if errors:
        raise ValueError("manifest validation failed:\n  - " + "\n  - ".join(errors))
    return data


def _get(data: Dict[str, Any], section: Optional[str], key: str) -> Any:
    holder = data if section is None else (data.get(section) or {})
    return holder.get(key)


def _set(data: Dict[str, Any], section: Optional[str], key: str, value: Any) -> None:
    holder = data if section is None else data[section]
    holder[key] = value


def _type_errors(data: Dict[str, Any]) -> List[str]:
    """Type-check (and coerce, where lossless) the manifest IN PLACE.

    Runs before anything is probed or written: a YAML type surprise used to
    surface only in apply mode, after step 1 had created an undeletable land
    site.
    """
    import re
    from datetime import date as _date

    errors: List[str] = []
    for section, key in _STRING_FIELDS:
        value = _get(data, section, key)
        if value is None or isinstance(value, str):
            continue
        label = key if section is None else f"{section}.{key}"
        errors.append(
            f"{label} must be a quoted string — YAML read it as "
            f"{type(value).__name__} {value!r} (quote it: {label.split('.')[-1]}: \"...\")"
        )

    for section, key in _FLOAT_FIELDS:
        value = _get(data, section, key)
        if value is None:
            continue
        label = key if section is None else f"{section}.{key}"
        if isinstance(value, bool):
            errors.append(f"{label} must be a number, got {value!r}")
            continue
        try:
            _set(data, section, key, float(value))
        except (TypeError, ValueError):
            errors.append(f"{label} must be a number, got {value!r}")

    # participants: a YAML list or a comma string → ONE comma string, which is
    # what every sub-verb's --participants takes. A raw list used to reach the
    # argv and crash the first device step — after step 1 had created the
    # undeletable land site.
    pp = data.get("participants")
    if pp is not None:
        items = pp if isinstance(pp, list) else str(pp).split(",")
        if not all(isinstance(x, str) for x in items):
            errors.append(f"participants must be e-mail addresses, got {pp!r}")
        else:
            emails = [x.strip() for x in items if x.strip()]
            bad = [x for x in emails if "@" not in x]
            if not emails or bad:
                errors.append(
                    "participants must be e-mail addresses (list or comma "
                    f"string), got {bad or pp!r}"
                )
            else:
                data["participants"] = ",".join(emails)

    ds = data.get("date_start")
    if ds is not None:
        # YAML turns an unquoted 2026-11-24 into a date/datetime. That one is
        # lossless, so coerce it rather than refuse.
        if isinstance(ds, datetime):
            ds = ds.strftime("%Y-%m-%dT%H:%M:%S")
        elif isinstance(ds, _date):
            ds = ds.isoformat()
        if not isinstance(ds, str) or not re.match(_DATE_RE, ds):
            errors.append(
                f"date_start must be YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS], got {ds!r}"
            )
        else:
            data["date_start"] = ds

    coords = [data.get(k) for k in ("lat", "lon", "height")]
    if any(c is not None for c in coords) and any(c is None for c in coords):
        errors.append(
            "lat/lon/height go together: give all three surveyed values or none "
            "(a partial set used to be silently overwritten by the receiver probe)"
        )
    elif data.get("lat") == 0.0 and data.get("lon") == 0.0:
        errors.append(
            "lat/lon are 0/0 — that is a receiver's empty static slot, not a "
            "position; give the real coordinates or leave them out"
        )
    errors.extend(_router_errors(data.get("router") or {}))
    return errors


def router_kind(router: Dict[str, Any]) -> Optional[str]:
    """``"teltonika"`` / ``"milesight"`` / ``None`` (no router block)."""
    if not router:
        return None
    kind = str(router.get("type") or "").strip().lower()
    if kind:
        return kind
    return "teltonika" if router.get("probe") else None


def _router_errors(router: Dict[str, Any]) -> List[str]:
    if not router:
        return []
    kind = router_kind(router)
    if kind is None:
        return ["router: give type (teltonika | milesight) or a RutOS probe IP"]
    if kind not in ROUTER_TYPES:
        return [f"router.type must be one of {', '.join(ROUTER_TYPES)}, got {kind!r}"]
    if kind == "teltonika":
        if not router.get("probe"):
            return ["router.type teltonika needs router.probe (the RutOS IP)"]
        extra = [k for k in ("ip", "serial", "iccid") if router.get(k)]
        if extra:
            return [
                f"router.{'/'.join(extra)}: a Teltonika is probed — these are "
                "Milesight-only keys (set type: milesight, or remove them)"
            ]
        return []
    errors = []
    if router.get("probe") or router.get("discover_phone_via"):
        errors.append(
            "router.probe/discover_phone_via are Teltonika (RutOS) only — a "
            "Milesight takes ip/serial/iccid from the manifest"
        )
    if not router.get("ip"):
        errors.append("router.type milesight needs router.ip")
    iccid = router.get("iccid")
    if iccid is not None and (
        not isinstance(iccid, str) or not iccid.isdigit() or not 18 <= len(iccid) <= 22
    ):
        errors.append(
            f"router.iccid must be the 18–22 digit ICCID as a quoted string, got {iccid!r}"
        )
    return errors


def _site_log_errors(data: Dict[str, Any]) -> List[str]:
    """Checks that keep the generated IGS site log truthful and M3G-valid."""
    errors: List[str] = []
    ant = data.get("antenna") or {}
    geo = data.get("geology") or {}

    if "serial" in ant and not str(ant["serial"]).strip():
        # M3G answers 422 "check the Antenna section" on an empty serial.
        errors.append("antenna.serial is empty — M3G refuses a site log without it")

    radome = (ant.get("radome") or "").strip()
    radome_serial = ant.get("radome_serial")
    if radome and radome.upper() != "NONE" and not radome_serial and ant.get("serial"):
        # With an unknown antenna serial the radome is created beside it with a
        # synthetic serial; a known-serial antenna is stocked, and so is its
        # radome — it is moved (or taken in) by serial.
        errors.append(
            f"antenna.radome is {radome} but antenna.radome_serial is missing — the "
            "radome is installed by serial; without it site log §4 says NONE"
        )
    if radome_serial and (not radome or radome.upper() == "NONE"):
        errors.append(
            "antenna.radome_serial given but antenna.radome is NONE/absent — "
            "set antenna.radome to the radome model"
        )
    if ant and not ant.get("model"):
        # Needed to take the antenna in (or create it at the station) when TOS
        # does not hold the serial, and to check a stocked one against.
        errors.append("antenna.model is required (IGS name, e.g. SEPPOLANT_X_MF)")

    mon = data.get("monument") or {}
    if mon.get("height") is not None:
        # The renderer maps the TOS monument model to §1 "Monument
        # Description" / "Foundation"; a missing or unmapped model silently
        # publishes STEEL MAST / STEEL RODS.
        from tostools.legacy.gps_metadata_functions import MONUMENT_MODEL_TO_IGS

        model = mon.get("model")
        if not model:
            errors.append(
                "monument.model is required with monument.height — without it "
                "site log §1 publishes the STEEL MAST default"
            )
        elif model not in MONUMENT_MODEL_TO_IGS:
            errors.append(
                f"monument.model {model!r} has no site-log mapping; one of: "
                + ", ".join(repr(k) for k in MONUMENT_MODEL_TO_IGS)
            )

    plate = data.get("station_plate")
    if plate is not None:
        code = plate.strip().upper()
        if code not in PLATE_NAMES:
            errors.append(
                f"station_plate must be one of {', '.join(PLATE_NAMES)}, got {plate!r}"
            )
        else:
            data["station_plate"] = code

    for key, allowed in (
        ("bedrock_type", BEDROCK_TYPES),
        ("bedrock_condition", BEDROCK_CONDITIONS),
    ):
        value = geo.get(key)
        if value is None:
            continue
        if value.strip().lower() not in allowed:
            errors.append(
                f"geology.{key} must be one of {', '.join(allowed)}, got {value!r}"
            )
        else:
            geo[key] = value.strip().lower()

    fs = geo.get("fracture_spacing")
    if fs is not None:
        norm = " ".join(fs.split()).lower()
        if norm not in FRACTURE_SPACINGS:
            errors.append(
                "geology.fracture_spacing must be one of "
                + ", ".join(repr(v) for v in FRACTURE_SPACINGS)
                + f", got {fs!r}"
            )
        else:
            geo["fracture_spacing"] = norm

    cutoff = (data.get("receiver") or {}).get("elevation_cutoff")
    if cutoff is not None and not -90.0 <= float(cutoff) <= 90.0:
        errors.append(
            f"receiver.elevation_cutoff must be -90..90 degrees, got {cutoff}"
        )

    nfz = geo.get("near_fault_zones")
    if nfz is not None:
        # TOS types this as a boolean (constraint ^(true|false)$, and 100 of
        # 118 GPS stations store true/false), so normalise to that spelling.
        # The site-log renderer maps TRUE/FALSE → YES/NO (tostools 8c2293e).
        text = nfz if isinstance(nfz, str) else None
        if isinstance(nfz, bool):
            geo["near_fault_zones"] = "true" if nfz else "false"
        elif text is not None and text.strip().lower() in ("true", "yes", "já", "ja"):
            geo["near_fault_zones"] = "true"
        elif text is not None and text.strip().lower() in ("false", "no", "nei"):
            geo["near_fault_zones"] = "false"
        else:
            errors.append(
                f"geology.near_fault_zones must be true/false (or yes/no), got {nfz!r}"
            )
    return errors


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


def clash_check(station_id: str, *, include_tos: bool = True) -> List[str]:
    """Return a list of ``"<source>: <code> = <name>"`` clash descriptions.

    Checks three namespaces, in order of authoritativeness:

    1. the GAMIT ``station.info`` (local, offline) — campaign + IGS processing codes;
    2. TOS — the Icelandic station database (marker namespace, incl. non-GPS stations);
    3. the IGS global site-log directory — the worldwide 4-char / DOMES namespace.

    ``include_tos=False`` skips (2): a resumed run's own station is in TOS by
    then, and the fail-closed TOS preflight checks it instead.

    An empty list means no known collision was found. The TOS and IGS checks are
    network-backed and best-effort: an unreachable service degrades to an empty
    result rather than failing the check, so this must never be the ONLY guard
    (``tos station add`` still enforces marker uniqueness at write time).
    """
    hits: List[str] = _station_info_clash(station_id)
    if include_tos:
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


def _probe_elevation_cutoff(host: str, port: int) -> Optional[float]:
    """PolaRx5 tracking elevation mask (deg) via ``getElevationMask``. Never raises.

    The reply carries a ``Tracking`` and a ``PVT`` line; IGS site log §3 asks
    for "the tracking cutoff as set in the receiver", so only ``Tracking`` is
    read. ``None`` when the receiver cannot be asked — nothing is then written
    and the renderer publishes its 0 deg default.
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
            # One retry: the receiver answers this (it is in the web UI), but a
            # reply can be lost while another session (the 5-min health job)
            # is on the control port — HRIC/VFLS returned nothing on a single
            # 0.8 s attempt and a full answer seconds later (2026-11-28).
            value = None
            for _ in range(2):
                value = parse_elevation_mask(
                    client.send_command("getElevationMask", wait_time=2.0)
                )
                if value is not None:
                    break
        finally:
            client.disconnect()
        return value
    except Exception:  # noqa: BLE001 — optional, the renderer defaults to 0
        return None


def _probe_position(host: str, port: int) -> Optional[Tuple[float, float, float, str]]:
    """Receiver position ``(lat, lon, height, source)`` — see
    :func:`receivers.cfg.probe.read_receiver_position`. Never raises.

    ``source`` is ``"static"`` or ``"pvt"``; either way it is a receiver
    estimate (metre-level), never a survey.
    """
    try:
        from ..cfg.probe import read_receiver_position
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
            return read_receiver_position(client)
        finally:
            client.disconnect()
    except Exception:  # noqa: BLE001 — position is optional, coords fall back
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
        return (
            instant.strftime("%Y-%m-%dT%H:%M:%S"),
            f"receiver uptime ({uptime_s}s ago)",
        )
    if from_uptime:
        return datetime.now(UTC).strftime("%Y-%m-%d"), "today (uptime unavailable)"
    return datetime.now(UTC).strftime("%Y-%m-%d"), "today"


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


#: Step title → stable key. The key is what the resume journal records and what
#: ``--mark-done`` takes, so it must never change for an existing step.
STEP_KEYS = {
    "port forwards (ensure)": "port-forwards",
    "station + site + stations.cfg": "station",
    "tectonic plate (site log §2)": "plate",
    "receiver warehouse intake": "receiver-intake",
    "receiver install": "receiver-install",
    "antenna warehouse intake": "antenna-intake",
    "antenna install": "antenna-install",
    "radome install (site log §4)": "radome-install",
    "antenna reference point (site log §4)": "antenna-arp",
    "monument": "monument",
    "monument inscription (site log §1)": "monument-inscription",
    "monument marker description (site log §1)": "monument-marker",
    "fracture spacing (site log §1)": "fracture-spacing",
    "receiver elevation cutoff (site log §3)": "receiver-cutoff",
    "antenna cable type (site log §4)": "antenna-cable-type",
    "antenna cable length (site log §4)": "antenna-cable-length",
    "router (modem)": "modem",
    "SIM": "sim",
    "install visit": "install-visit",
}

#: Steps that create a device TOS lacked. Exempt from the resume drift check.
INTAKE_STEP_KEYS = frozenset({"receiver-intake", "antenna-intake"})

#: The ONE vitjun an onboarding records (bgo, 2026-12-10). Every device step
#: runs with --no-vitjun; this visit, dated at the install instant with the
#: manifest participants, is the record that somebody installed the station.
INSTALL_VISIT_WORK = "Station {sid} install"


class Step:
    """One onboarding step: a title and the argv that runs it (apply mode).

    ``runner`` picks the CLI the argv belongs to: ``"cfg"`` (a ``receivers
    cfg`` verb) or ``"tos"`` (a GPS-profiled ``tosGPS station`` verb, for the
    station attributes no cfg verb writes).
    """

    def __init__(
        self, title: str, argv: List[str], note: str = "", runner: str = "cfg"
    ):
        self.title = title
        self.argv = argv
        self.note = note
        self.runner = runner
        #: Stable journal / ``--mark-done`` name, from :data:`STEP_KEYS`.
        self.key = STEP_KEYS[title]

    def command_line(self) -> str:
        # shlex.join: the failure message tells operators to PASTE these, and
        # values such as "51-200 cm" or "GPS stál-fjórfótur" contain spaces.
        prefix = "receivers cfg" if self.runner == "cfg" else "tosGPS station"
        return f"{prefix} {shlex.join(self.argv)}"


def _set_attr_step(
    sid: str, subtype: str, field: str, value: Any, title: str, no_dry: List[str]
) -> Step:
    """``cfg set-attr`` for one device attribute, dated from the install.

    No ``--date``: set-attr dates a first-time add from the device's install
    date, which is the shared onboarding instant. No ``--change``/``--correct``
    either — on a fresh install the value is absent, and if warehouse intake
    already recorded a DIFFERENT one, set-attr refusing (and the run stopping)
    is the right outcome: one of the two is wrong and a human must say which.
    """
    return Step(
        title,
        [
            "set-attr",
            "--station",
            sid,
            "--subtype",
            subtype,
            "--field",
            field,
            "--value",
            str(value),
        ]
        + no_dry,
    )


def intake_instant(start: str) -> str:
    """The warehouse-intake instant for a device installed at ``start``.

    One minute before the install, so the warehouse join is a real (if short)
    period rather than a zero-length one closed at the instant it opened. A
    bare date is noon downstream, as every cfg verb promotes it.
    """
    text = start if "T" in start else f"{start}T12:00:00"
    return (datetime.fromisoformat(text) - timedelta(minutes=1)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def _warehouse() -> str:
    """The fleet's standard intake location (``B9 - Kjallari - Jörð``)."""
    from ..cfg.operations import DEFAULT_WAREHOUSE

    return str(DEFAULT_WAREHOUSE)


def _synthetic_antenna_steps(
    m: Dict[str, Any],
    sid: str,
    start: str,
    participants: str,
    intake: Set[str],
    no_dry: List[str],
) -> List[Step]:
    """An antenna with no known serial: created AT the station.

    ``add-antenna --station`` mints ``antenna-<STID>-<YYYYMMDD>`` from the
    install date — the pinned start keeps it the same on a re-run — and joins
    it with its height and azimuth. Its radome is created beside it when TOS
    does not hold one (synthetic too when the manifest gives no serial), or
    moved from the warehouse by serial when it does.
    """
    ant = m.get("antenna") or {}
    radome = (ant.get("radome") or "").strip()
    has_radome = bool(radome) and radome.upper() != "NONE"
    argv = [
        "add-antenna",
        "--station",
        sid,
        "--model",
        str(ant["model"]),
        "--date-start",
        start,
    ]
    if has_radome and "radome" in intake:
        argv += ["--radome", radome]
        if ant.get("radome_serial"):
            argv += ["--radome-serial", str(ant["radome_serial"])]
    else:
        argv += ["--radome", "NONE"]
    if ant.get("antenna_height") is not None:
        argv += ["--antenna-height", str(ant["antenna_height"])]
    if ant.get("azimuth") is not None:
        argv += ["--azimuth", str(ant["azimuth"])]
    steps = [
        Step(
            "antenna warehouse intake",
            [],
            "skipped: serial unknown — created at the station",
        ),
        Step(
            "antenna install",
            argv + no_dry,
            f"model={ant['model']}, serial unknown → synthetic antenna-{sid}-<date>",
        ),
    ]
    if not has_radome:
        steps.append(Step("radome install (site log §4)", [], "skipped: no radome"))
    elif "radome" in intake:
        steps.append(
            Step(
                "radome install (site log §4)",
                [],
                f"created with the antenna (model={radome})",
            )
        )
    else:
        steps.append(
            Step(
                "radome install (site log §4)",
                [
                    "move-device",
                    "--subtype",
                    "radome",
                    "--serial",
                    str(ant["radome_serial"]),
                    "--to",
                    sid,
                    "--date",
                    start,
                    "--participants",
                    participants,
                    "--no-vitjun",
                ]
                + no_dry,
                f"model={radome}",
            )
        )
    return steps


def build_plan(
    m: Dict[str, Any],
    serial: str,
    start: str,
    dry_run: bool,
    elevation_cutoff: Optional[float] = None,
    coords_provisional: bool = False,
    intake: Optional[Set[str]] = None,
) -> List[Step]:
    """Build the ordered step list from the manifest + probed serial.

    ``intake`` is :func:`~.onboard_preflight.plan_intake`'s decision: which
    devices TOS does not hold and the run creates. ``None`` (no TOS lookup,
    e.g. ``--skip-preflight``) keeps the old assumption — the receiver is
    taken in unless ``receiver.in_tos``, everything else is already stocked.

    ``elevation_cutoff`` is the PROBED tracking mask; ``receiver.
    elevation_cutoff`` in the manifest overrides it. ``coords_provisional``
    marks lat/lon/height as a receiver fix, so add-tos-station does not label
    them surveyed.
    """
    sid = m["station_id"].upper()
    rx = m.get("receiver") or {}
    rx_probe = rx.get("probe")
    rx_type = rx.get("type") or "PolaRX5"
    rx_port = rx.get("control_port")
    ant = m.get("antenna") or {}
    mon = m.get("monument") or {}
    router = m.get("router") or {}
    participants = m.get("participants") or "bgo@vedur.is"
    if intake is None:
        intake = set() if rx.get("in_tos") else {"receiver"}
        if ant.get("model") and not ant.get("serial"):
            intake.add("antenna-station")
    taken_in_at = intake_instant(start)

    steps: List[Step] = []
    # Attribute writes run AFTER every device is joined. A failed run cannot
    # be resumed, so a refused or reindex-lagged attribute write must never
    # strand the monument/modem/SIM un-joined — at worst it leaves a few
    # low-stakes values to set by hand.
    attrs: List[Step] = []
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
    if coords_provisional and _have_coords(m):
        argv += ["--coords-provisional"]
    if m.get("site_name"):
        argv += ["--site-name", m["site_name"]]
    if m.get("continuity"):
        argv += ["--continuity", m["continuity"]]
    if m.get("operational_class"):
        argv += ["--operational-class", m["operational_class"]]
    if m.get("in_network_epos"):
        argv += ["--in-network-epos", m["in_network_epos"]]
    geo = m.get("geology") or {}
    for flag, key in (
        ("--geological-characteristic", "characteristic"),
        ("--bedrock-type", "bedrock_type"),
        ("--bedrock-condition", "bedrock_condition"),
        ("--is-near-fault-zones", "near_fault_zones"),
    ):
        if geo.get(key) is not None:
            argv += [flag, str(geo[key])]
    argv += no_dry
    steps.append(Step("station + site + stations.cfg", argv))

    # Tectonic plate (site log §2). A station attribute no cfg verb writes,
    # so it goes through tosGPS (GPS-profiled: the marker cannot resolve to a
    # SIL/DOAS station). Undated → the station's date_start.
    plate = m.get("station_plate")
    if plate:
        attrs.append(
            Step(
                "tectonic plate (site log §2)",
                ["set", sid, "tectonic_plate", PLATE_NAMES[plate], "--date", start]
                + no_dry,
                runner="tos",
            )
        )
    else:
        attrs.append(
            Step(
                "tectonic plate (site log §2)",
                [],
                "skipped: station_plate missing — site log §2 will say UNKNOWN",
            )
        )
    # Fracture spacing (site log §1): a station attribute `tos station add`
    # has no flag for, so it goes the same way as the plate.
    fracture = (m.get("geology") or {}).get("fracture_spacing")
    if fracture:
        attrs.append(
            Step(
                "fracture spacing (site log §1)",
                ["set", sid, "fracture_spacing", fracture, "--date", start] + no_dry,
                runner="tos",
            )
        )

    # 2. Receiver warehouse intake — only when TOS does not hold the serial.
    if "receiver" not in intake:
        steps.append(
            Step(
                "receiver warehouse intake",
                [],
                "skipped: receiver already in TOS",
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
        argv += ["--date-start", taken_in_at]
        argv += no_dry
        steps.append(
            Step("receiver warehouse intake", argv, "not in TOS — taken in first")
        )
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
            "--no-vitjun",
        ] + no_dry
        steps.append(Step("receiver install", argv))
        cutoff = rx.get("elevation_cutoff")
        if cutoff is None:
            cutoff = elevation_cutoff
        if cutoff is not None:
            attrs.append(
                _set_attr_step(
                    sid,
                    "gnss_receiver",
                    "elevation_cutoff",
                    float(cutoff),
                    "receiver elevation cutoff (site log §3)",
                    no_dry,
                )
            )
    else:
        steps.append(Step("receiver install", [], "skipped: no probed serial"))

    # 4. Antenna (+ radome). Unknown serial → created at the station with
    #    the synthetic serial (it could never be found in a warehouse by it).
    if "antenna-station" in intake:
        steps.extend(
            _synthetic_antenna_steps(m, sid, start, participants, intake, no_dry)
        )
    elif ant.get("serial"):
        if "antenna" in intake:
            argv = [
                "add-antenna",
                "--warehouse",
                _warehouse(),
                "--model",
                str(ant.get("model") or ""),
                "--serial",
                str(ant["serial"]),
            ]
            radome = (ant.get("radome") or "").strip()
            if "radome" in intake:
                argv += [
                    "--radome",
                    radome,
                    "--radome-serial",
                    str(ant["radome_serial"]),
                ]
            else:
                argv += ["--radome", "NONE"]
            argv += ["--date-start", taken_in_at] + no_dry
            what = "antenna + radome" if "radome" in intake else "antenna"
            steps.append(
                Step(
                    "antenna warehouse intake",
                    argv,
                    f"{what} not in TOS — taken in first",
                )
            )
        else:
            steps.append(
                Step("antenna warehouse intake", [], "skipped: antenna already in TOS")
            )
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
        if ant.get("azimuth") is not None:
            argv += ["--azimuth", str(ant["azimuth"])]
        # ALWAYS --no-radome: the companion-radome inference only works when
        # exactly one radome shares the antenna's join, which is never true in
        # a stocked warehouse — and with `radome: NONE` it could still move an
        # unrelated unit. The radome is installed explicitly, by serial, below.
        argv += ["--no-radome", "--participants", participants, "--no-vitjun"]
        argv += no_dry
        steps.append(Step("antenna install", argv, f"model={ant.get('model') or '?'}"))

        radome = (ant.get("radome") or "").strip()
        if radome and radome.upper() != "NONE":
            argv = [
                "move-device",
                "--subtype",
                "radome",
                "--serial",
                str(ant["radome_serial"]),
                "--to",
                sid,
                "--date",
                start,
                "--participants",
                participants,
                "--no-vitjun",
            ] + no_dry
            steps.append(
                Step(
                    "radome install (site log §4)",
                    argv,
                    f"model={radome}",
                )
            )
        else:
            steps.append(Step("radome install (site log §4)", [], "skipped: no radome"))

    else:
        steps.append(
            Step(
                "antenna install",
                [],
                "skipped: antenna.serial and antenna.model missing",
            )
        )

    if ant.get("serial") or "antenna-station" in intake:
        if ant.get("reference_point"):
            attrs.append(
                _set_attr_step(
                    sid,
                    "antenna",
                    "antenna_reference_point",
                    ant["reference_point"],
                    "antenna reference point (site log §4)",
                    no_dry,
                )
            )
        for key, code, title in (
            ("cable_type", "cable_type", "antenna cable type (site log §4)"),
            ("cable_length", "cable_length", "antenna cable length (site log §4)"),
        ):
            if ant.get(key) not in (None, ""):
                attrs.append(
                    _set_attr_step(sid, "antenna", code, ant[key], title, no_dry)
                )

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
        # add-monument opens the install geometry itself: offsets 0.0 and
        # this measured depth, all at the install instant.
        if mon.get("foundation_depth") is not None:
            argv += ["--foundation-depth", str(mon["foundation_depth"])]
        argv += no_dry
        steps.append(Step("monument", argv))
        # add-monument has no flag for these; set-attr dates them from the
        # monument's install (= start).
        if mon.get("inscription"):
            attrs.append(
                _set_attr_step(
                    sid,
                    "monument",
                    "inscription",
                    mon["inscription"],
                    "monument inscription (site log §1)",
                    no_dry,
                )
            )
        if mon.get("marker_description"):
            attrs.append(
                _set_attr_step(
                    sid,
                    "monument",
                    "marker_description",
                    mon["marker_description"],
                    "monument marker description (site log §1)",
                    no_dry,
                )
            )
    else:
        steps.append(Step("monument", [], "skipped: monument.height missing"))

    # 6–7. Router / modem + SIM
    steps += _router_steps(router, sid, start, participants, no_dry)

    # 8. The one install visit — LAST, so it records only what was installed
    # and a failed device step never leaves a visit claiming more.
    installed = []
    if serial and rx_probe:
        installed.append(f"receiver {rx_type} {serial}")
    if ant.get("serial"):
        a = f"antenna {ant.get('model') or '?'} {ant['serial']}"
        radome = (ant.get("radome") or "").strip()
        if radome and radome.upper() != "NONE":
            a += f" + radome {radome} {ant.get('radome_serial') or '?'}"
        installed.append(a)
    if mon.get("height") is not None:
        installed.append(f"monument {mon.get('model') or ''}".strip())
    kind = router_kind(router)
    if kind == "milesight" and router.get("serial"):
        r = f"router {router.get('model') or MILESIGHT_DEFAULT_MODEL} {router['serial']}"
        if router.get("iccid"):
            r += f" + SIM {router['iccid']}"
        installed.append(r)
    elif kind == "teltonika":
        installed.append("router + SIM")
    visit_argv = [
        "visit",
        "--station",
        sid,
        "--work",
        INSTALL_VISIT_WORK.format(sid=sid),
        "--date",
        start,
        "--type",
        "onsite",
        "--reason",
        "change",
        "--participants",
        participants,
    ]
    if installed:
        visit_argv += ["--comment", "; ".join(installed)]
    visit = Step("install visit", visit_argv + no_dry, f"participants={participants}")
    return steps + attrs + [visit]


def _router_steps(
    router: Dict[str, Any],
    sid: str,
    start: str,
    participants: str,
    no_dry: List[str],
) -> List[Step]:
    """The modem + SIM steps for the manifest's router (see :data:`ROUTER_TYPES`).

    Both run with --no-vitjun (the install visit records them) and the shared
    install instant.
    """
    kind = router_kind(router)
    tail = ["--date", start, "--participants", participants, "--no-vitjun"] + no_dry
    if kind == "teltonika":
        modem = Step(
            "router (modem)",
            ["replace-modem", "--station", sid, "--probe", str(router["probe"])] + tail,
        )
        argv = ["replace-sim", "--station", sid, "--probe", str(router["probe"])]
        if router.get("discover_phone_via"):
            argv += [
                "--discover-phone",
                "--discover-phone-via",
                str(router["discover_phone_via"]),
            ]
        return [modem, Step("SIM", argv + tail)]
    if kind == "milesight":
        model = str(router.get("model") or MILESIGHT_DEFAULT_MODEL)
        if router.get("serial"):
            modem = Step(
                "router (modem)",
                [
                    "replace-modem",
                    "--station",
                    sid,
                    "--new-serial",
                    str(router["serial"]),
                    "--new-model",
                    model,
                    "--router-type",
                    model,
                    "--manufacturer",
                    "Milesight",
                    "--ip",
                    str(router["ip"]),
                ]
                + tail,
                f"model={model}",
            )
        else:
            modem = Step(
                "router (modem)",
                [],
                "skipped: router.serial missing and not readable from the router "
                "(web UI Status → Overview)",
            )
        if router.get("iccid"):
            argv = [
                "replace-sim",
                "--station",
                sid,
                "--serial",
                str(router["iccid"]),
                "--ip",
                str(router["ip"]),
                "--model",
                "sim kort",
            ]
            if router.get("provider"):
                argv += ["--provider", str(router["provider"])]
            if router.get("phone"):
                argv += ["--phone", str(router["phone"])]
            sim = Step("SIM", argv + tail)
        else:
            sim = Step(
                "SIM",
                [],
                "skipped: router.iccid missing (web UI Status → Cellular)",
            )
        return [modem, sim]
    return [
        Step("router (modem)", [], "skipped: no router in the manifest"),
        Step("SIM", [], "skipped: no router in the manifest"),
    ]


def _milesight_serial(ip: str) -> Optional[str]:
    """The router's serial from its API status summary, or None. Never raises."""
    try:
        from ..cfg.milesight_api import MilesightClient

        with MilesightClient(ip) as client:
            client.connect()
            summary = client.get_config("yruo_status", base="summary")
    except Exception:  # noqa: BLE001 — optional; the manifest can carry it
        return None

    def find(node: Any) -> Optional[str]:
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() == "sn" and isinstance(v, str) and v.strip():
                    return v.strip()
                hit = find(v)
                if hit:
                    return hit
        elif isinstance(node, list):
            for v in node:
                hit = find(v)
                if hit:
                    return hit
        return None

    return find(summary)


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


#: Read-only views of okada's /D/DATABASE/CAMP (laptop NFS mirror, okada itself).
_CAMP_DIRS = ("/mnt_data/gps_database/CAMP", "/D/DATABASE/CAMP")


def _shortest_list_ice(dirs: Tuple[str, ...] = _CAMP_DIRS) -> Optional[str]:
    """Name of the shortest ``list_ice1..6`` (the GAMIT sub-network a new
    station joins — bgo, 2026-12-10), or ``None`` when no mirror is readable."""
    for d in dirs:
        files = [Path(d) / f"list_ice{i}" for i in range(1, 7)]
        sizes = {}
        for f in files:
            try:
                sizes[f.name] = len(
                    [ln for ln in f.read_text().splitlines() if ln.strip()]
                )
            except OSError:
                continue
        if sizes:
            return min(sizes, key=lambda k: (sizes[k], k))
    return None


def _area_section(area: str) -> Optional[str]:
    """Top-level section of station_areas.yaml that defines ``area``
    (``volcanic_areas`` / ``regional_areas`` / ``monitoring_areas``), or None."""
    try:
        import yaml

        from ..db.seeder import resolve_areas_yaml

        data = yaml.safe_load(resolve_areas_yaml().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a hint only; never fail the run on it
        return None
    for section, body in (data or {}).items():
        if str(section).endswith("_areas") and isinstance(body, dict) and area in body:
            return str(section)
    return None


def _okada_gamit_notes(
    m: Dict[str, Any], sid: str, start: Optional[str] = None
) -> List[str]:
    """Compute the okada GAMIT analysis-lane entries (lfile./list_ice*/list_imo).

    ``tosGPS syncMeta`` writes station.info but NOT these three; a new station
    needs an idempotent append on okada (as gpsops) to enter the GLOBK analysis
    lane. The lfile. apriori is ECEF XYZ (from lat/lon/height) + a GLOBK
    TimetoYearf epoch; velocities are placeholders (``NEED TO UPDATE``).

    The epoch is the day of the RESOLVED install instant ``start`` — the one
    every device carries — never re-read from the manifest (a bare or absent
    ``date_start`` used to fall back to the day the notes were printed).
    """
    ecef = _ecef_xyz(m)
    if ecef is None:
        return ["(okada lfile./list_ice*/list_imo: skip — no coordinates)"]
    x, y, z = ecef
    from gtimes.timefunc import TimetoYearf

    d = (
        datetime.fromisoformat(str(start)[:10])
        if start
        else datetime.now(UTC).replace(tzinfo=None)
    )
    epoch = TimetoYearf(d.year, d.month, d.day)
    ice = _shortest_list_ice()
    ice_line = (
        f"  /D/DATABASE/CAMP/{ice:<11} += {sid.lower()}   (the shortest list_ice*)"
        if ice
        else f"  /D/DATABASE/CAMP/list_ice<N> += {sid.lower()}   "
        "(pick the shortest: wc -l list_ice[1-6])"
    )

    lf = (
        f" {sid.upper()}_GPS {x:12.4f}  {y:12.4f}  {z:12.4f}   "
        f"0.00000  0.00000  0.00000  {epoch:.4f} NEED TO UPDATE"
    )
    return [
        "okada GAMIT analysis lane (idempotent append as gpsops@okada):",
        f"  /D/DATABASE/GAMIT/lfile.    += {lf}",
        ice_line,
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


def _post_onboarding_notes(
    m: Dict[str, Any],
    sid: str,
    start: Optional[str] = None,
    marker: Optional[str] = None,
) -> List[str]:
    """Cross-tool steps that finish a greenfield install, printed as a checklist.

    These are deliberately NOT auto-run by the orchestrator: they span three
    tools and two hosts (``rec-config`` on the receiver, ``db seed`` on the
    Grafana DB, ``tosGPS syncMeta`` on the GAMIT metadata, and the okada GAMIT
    analysis lane) and several are fleet-wide operations. A human runs them
    after the TOS sequence lands.

    ``start`` is the resolved install instant (dates the lfile. epoch);
    ``marker`` the receiver's probed MarkerName (None = not probed).
    """
    notes = [
        # Materialise [SID] into the gps-config-data repo (the local copy
        # add-tos-station writes is overwritten by the sync timer).
        f"receivers cfg add-station {sid} --global --push --no-dry-run  "
        "— materialise [SID] into gps-config-data",
    ]
    if marker is None or marker.strip().upper() != sid.upper():
        # Receiver marker → the settled 4-char code (setMarkerParameters).
        found = f"is {marker!r}" if marker is not None else "was not read"
        notes.append(
            f"receivers rec-config {sid} --push <config with "
            f"'setMarkerParameters, \"{sid}\"'> — the receiver MarkerName {found}; "
            "set it to the station code"
        )
    notes += [
        # Grafana station table/map/areas: stations.cfg + station_areas.yaml.
        "receivers db seed --only stations ; receivers db seed --only coordinates ; "
        "receivers db seed --only areas  — Grafana (station/coords/area membership)",
        # GAMIT analysis lane: regenerate station.info from TOS into the repo.
        f"tosGPS syncMeta {sid} --update --type gamit-station-info "
        "--write-repo --push --non-interactive  — GAMIT station.info",
    ]
    if m.get("regional_area"):
        area = str(m["regional_area"])
        section = _area_section(area)
        where = (
            f"{section}.{area}.stations"
            if section
            else f"'{area}' (NOT found in station_areas.yaml — check the name)"
        )
        notes.append(
            f"station_areas.yaml: add {sid} to {where}, and to every other list "
            "its neighbours are in (volcanic_/regional_/monitoring_areas); "
            "commit+push, then receivers db seed --only areas  "
            "— Grafana map area membership"
        )
    notes += _okada_gamit_notes(m, sid, start)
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


def _run_tos_station_verb(argv: List[str]) -> int:
    """Run a ``tosGPS station`` verb (GPS-profiled). Returns its exit code.

    Same handler + profile ``tosGPS`` itself dispatches to, so the marker is
    resolved among GPS stations only.
    """
    from tostools.search_selectors import gps_profile
    from tostools.tos import _station_main

    try:
        return int(_station_main(list(argv), profile=gps_profile()) or 0)
    except SystemExit as exc:  # argparse bailed on a value we built
        return int(exc.code or 2)


def _have_coords(m: Dict[str, Any]) -> bool:
    """All three coordinates present (``is None``: 0.0 is a coordinate)."""
    return all(m.get(k) is not None for k in ("lat", "lon", "height"))


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _tos_lookup() -> Any:
    """The read-only TOS lookup the preflight and resume checks use."""
    from .onboard_preflight import TosLookup

    return TosLookup()


def onboard_station(args: argparse.Namespace) -> int:
    """Run ``cfg onboard-station``. ``args`` comes from the registered parser."""
    from .onboard_journal import (
        PIN_TOLERANCE_S,
        Journal,
        drop_plan,
        load_plan,
        manifest_hash,
        plan_path,
        save_plan,
    )
    from .onboard_preflight import (
        INSTALL_STEPS,
        PreflightUnavailableError,
        already_installed,
        find_install_visit,
        plan_intake,
        preflight,
        recheck_absent,
    )

    dry_run = not args.no_dry_run
    want_json = bool(getattr(args, "json", False))
    resume = bool(getattr(args, "resume", False))
    mark_done: List[str] = list(getattr(args, "mark_done", None) or [])
    skip_preflight = bool(getattr(args, "skip_preflight", False))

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
    if mark_done and not resume:
        warn("❌ --mark-done only makes sense with --resume.")
        return 2
    if skip_preflight and dry_run:
        warn("❌ --skip-preflight is for the real run; a dry-run IS the preflight.")
        return 2

    # ---- Journal: a previous run of this station -----------------------
    try:
        journal = Journal.load(sid)
    except ValueError as exc:
        warn(f"❌ {exc}")
        return 2
    if resume:
        if journal is None:
            warn(
                f"❌ --resume: no onboarding journal for {sid} "
                f"(looked for {Journal(sid, '').path})."
            )
            return 2
        if journal.complete:
            say(f"✅ onboarding of {sid} already completed — nothing to resume.")
            return 0
        if m.get("date_start") and m["date_start"] != journal.start:
            warn(
                f"❌ manifest date_start {m['date_start']} differs from the install "
                f"instant the first run wrote ({journal.start}). The devices already "
                "in TOS carry that instant; remove date_start or set it back."
            )
            return 2
    elif journal is not None:
        warn(
            f"❌ a previous onboarding run of {sid} exists ({journal.path}). "
            "Resume it with --resume, or — only if nothing it wrote is left in "
            "TOS — delete the journal and start over."
        )
        return 2
    station_written = (
        resume
        and journal is not None
        and (journal.is_done("station") or "station" in mark_done)
    )

    # ---- Clash check (before anything writes) ---------------------------
    # On resume the station is our own by now: the TOS marker check is left
    # to the preflight, which verifies it is the manifest's station.
    clashes = clash_check(sid, include_tos=not station_written)
    if clashes:
        warn(f"❌ 4-char code {sid} clashes with an existing GAMIT/IGS code:")
        for c in clashes:
            warn(f"   {c}")
        warn("   Pick a different station_id. Nothing was written.")
        return 2

    rx = m.get("receiver") or {}
    rx_probe = rx.get("probe")
    rx_type = rx.get("type") or "PolaRX5"
    rx_port = rx.get("control_port")

    serial: Optional[str] = None
    uptime_s: Optional[int] = None
    #: The receiver's probed MarkerName (None = not probed).
    marker: Optional[str] = None
    #: lat/lon/height came from the receiver, not the manifest (a survey).
    coords_provisional = False
    cutoff: Optional[float] = None
    parser: Optional[argparse.ArgumentParser] = None
    pf_step = _port_forward_step(m, dry_run)

    if resume and journal is not None:
        # ---- Resume: reuse what the first run resolved ------------------
        # Never re-probe or re-derive: uptime has moved on, and a different
        # instant or position would split the TOS session the devices
        # already in TOS opened.
        serial = journal.serial or None
        cutoff = journal.elevation_cutoff
        if not _have_coords(m) and journal.position:
            m["lat"], m["lon"], m["height"] = journal.position
            coords_provisional = journal.position_provisional
        start, provenance = journal.start, f"resumed from {journal.path}"
        pf_step = None  # additive-only, and the first run already ran it
    else:
        # ---- Port-forward pre-flight -----------------------------------
        # The receiver probe reaches the box through the router's
        # forwarded control port, so in apply mode the forwards must exist
        # first. ensure-port-forwards is additive-only (never edits
        # existing rules), so it is safe to run whenever a router +
        # receiver LAN IP are given.
        if not dry_run and pf_step:
            parser = _build_cfg_parser()
            say(f"\n{'─' * 60}\n[pre-flight] {pf_step.title}\n{'─' * 60}")
            rc = _run_cfg_subverb(parser, pf_step.argv)
            if rc != 0:
                warn(f"❌ port-forward pre-flight failed with exit {rc} — stopping.")
                return rc

        # ---- Probe the receiver once -----------------------------------
        if rx_probe:
            identity = _probe_identity(str(rx_probe), rx_port, rx_type)
            if identity is None:
                warn(
                    f"⚠️  receiver unreachable at {rx_probe}:{rx_port or 28784} — "
                    "cannot derive serial/uptime"
                )
                if not _have_coords(m):
                    warn(
                        "   No surveyed coordinates either — cannot continue in a "
                        "useful way."
                    )
                    return 1
            else:
                serial = identity.serial
                marker = getattr(identity, "marker_name", None)
                say(
                    f"↳ receiver: serial={identity.serial} model={identity.model_raw} "
                    f"fw={identity.firmware_version}"
                )
                uptime_s = _uptime_seconds(str(rx_probe), int(rx_port or 28784))
                if rx.get("elevation_cutoff") is None and rx_type.lower().startswith(
                    "polarx"
                ):
                    cutoff = _probe_elevation_cutoff(
                        str(rx_probe), int(rx_port or 28784)
                    )
                    if cutoff is not None:
                        say(f"↳ elevation cutoff (tracking): {cutoff:g} deg")
                if not _have_coords(m):
                    pos = _probe_position(str(rx_probe), int(rx_port or 28784))
                    if pos:
                        m["lat"], m["lon"], m["height"] = pos[:3]
                        coords_provisional = True
                        say(
                            f"↳ position (receiver {pos[3]} fix, provisional): "
                            f"lat={pos[0]:.9f} lon={pos[1]:.9f} height={pos[2]:.4f}"
                        )

        start, provenance = derive_start_time(
            m.get("date_start"), bool(m.get("date_from_uptime")), uptime_s
        )

        # ---- Reuse the dry-run's pin (same manifest) --------------------
        # What the operator reviewed in the dry-run is what gets written:
        # uptime is re-read here, so without the pin the instant drifts by
        # the probe jitter (SVHC: :11 → :12) and a probed position jitters.
        pinned = None if dry_run else load_plan(sid)
        if pinned is not None and pinned.get("manifest_hash") != manifest_hash(
            args.manifest
        ):
            say("↳ manifest changed since the dry-run — its plan is not reused")
            pinned = None
        if pinned is not None:
            if pinned.get("serial") and serial and pinned["serial"] != serial:
                warn(
                    f"❌ the receiver now reports serial {serial}, the dry-run saw "
                    f"{pinned['serial']}. Run the dry-run again. Nothing was written."
                )
                return 2
            p_start = pinned.get("start")
            if p_start and not m.get("date_start"):
                if uptime_s and "T" in start and "T" in str(p_start):
                    gap = abs(
                        (
                            datetime.fromisoformat(start)
                            - datetime.fromisoformat(str(p_start))
                        ).total_seconds()
                    )
                    if gap > PIN_TOLERANCE_S:
                        warn(
                            f"❌ receiver uptime now dates the install {start}, the "
                            f"dry-run pinned {p_start} ({gap:.0f} s apart): the "
                            "receiver has rebooted since, so its uptime no longer "
                            "dates the install.\n"
                            f"   Set date_start: {p_start} in the manifest (or the "
                            "real power-on time) and run again. Nothing was written."
                        )
                        return 2
                start = str(p_start)
                provenance = f"pinned by the dry-run ({plan_path(sid)})"
            if coords_provisional and pinned.get("position"):
                m["lat"], m["lon"], m["height"] = pinned["position"]
    say(f"↳ install instant: {start}  ({provenance})")

    # ---- Warnings for things the manifest left out ----------------------
    ant = m.get("antenna") or {}
    mon = m.get("monument") or {}
    if not ant.get("serial"):
        warn("⚠️  antenna.serial missing — antenna install step will be skipped")
    if mon.get("height") is None:
        warn("⚠️  monument.height missing — monument step will be skipped")
    if not _have_coords(m) and not station_written:
        # Refuse BEFORE any TOS write: without a position the plan would
        # register the station (an undeletable land site) with whatever the
        # probe left behind — on SVHC that was 0°N 0°E.
        warn(
            "❌ no position: the manifest has no lat/lon/height and the receiver "
            "gave neither a static position nor a PVT fix.\n"
            "   Add lat/lon/height (ellipsoidal) to the manifest. Nothing was written."
        )
        return 2
    if coords_provisional:
        warn(
            "⚠️  no surveyed coordinates — using the receiver's own fix "
            "(metre-level, provisional; replace when surveyed)"
        )
    geo = m.get("geology") or {}
    # fracture_spacing has no catalog default: absent, §1 keeps its hint text.
    defaulted = [
        k for k in GEOLOGY_KEYS if k != "fracture_spacing" and geo.get(k) is None
    ]
    if defaulted:
        warn(
            "⚠️  geology." + "/".join(defaulted) + " not given — TOS catalog defaults "
            "(bedrock / igneous / weathered / near faults yes) will be published "
            "in site log §1 as if surveyed"
        )
    if not m.get("station_plate"):
        warn("⚠️  station_plate missing — site log §2 Tectonic Plate will say UNKNOWN")
    if serial and rx.get("elevation_cutoff") is None and cutoff is None:
        warn(
            "⚠️  elevation cutoff not read from the receiver and not in the manifest "
            "— nothing is written; site log §3 publishes its 0 deg default"
        )

    # ---- Build the plan --------------------------------------------------
    # A Milesight's serial, when the manifest leaves it out, is read from the
    # router's API (the ICCID is not readable there — it must be given).
    router_m = m.get("router") or {}
    if router_kind(router_m) == "milesight" and not router_m.get("serial"):
        sn = _milesight_serial(str(router_m["ip"]))
        if sn:
            router_m["serial"] = sn
            say(f"↳ router: Milesight serial={sn} (read from the router)")
        else:
            warn(
                f"⚠️  router.serial missing and the Milesight at {router_m['ip']} "
                "did not give it — the router step will be skipped"
            )

    # ---- Which devices does TOS lack? (decides the intake steps) --------
    # Read-only and fail-closed like the preflight it feeds: an unreadable
    # TOS must not read as "nothing exists, create everything".
    look: Any = None
    intake: Optional[Set[str]] = None
    intake_findings: List[Any] = []
    if not skip_preflight:
        done_so_far = (
            set(journal.completed) if (resume and journal is not None) else set()
        )
        done_so_far.update(mark_done)
        try:
            look = _tos_lookup()
            intake, intake_findings = plan_intake(m, serial or "", done_so_far, look)
        except PreflightUnavailableError as exc:
            warn(f"❌ TOS device lookup could not run: {exc}")
            warn("   Nothing was written. Retry when TOS is reachable.")
            return 1
    else:
        warn(
            "⚠️  --skip-preflight: devices are assumed stocked in TOS (only the "
            "receiver is taken in, unless receiver.in_tos)."
        )

    plan = build_plan(
        m,
        serial or "",
        start,
        dry_run,
        elevation_cutoff=cutoff,
        coords_provisional=coords_provisional,
        intake=intake,
    )
    if dry_run and pf_step:
        plan = [pf_step] + plan
    by_key = {s.key: s for s in plan}

    unknown = [k for k in mark_done if k not in by_key or not by_key[k].argv]
    if unknown:
        runnable = ", ".join(s.key for s in plan if s.argv)
        warn(f"❌ --mark-done: no such step in this plan: {', '.join(unknown)}")
        warn(f"   steps: {runnable}")
        return 2
    done = set(journal.completed) if (resume and journal is not None) else set()
    done.update(mark_done)

    # A done step whose argv changed means the manifest was edited under a
    # write that already happened — TOS no longer matches the manifest.
    if resume and journal is not None:
        drifted = [
            (s, rec)
            for s in plan
            # An intake step's argv depends on what TOS held when it was
            # planned (the radome rides along only if it was missing too), so
            # once it has run its argv is history, not a manifest value.
            if s.argv
            and s.key not in INTAKE_STEP_KEYS
            and (rec := journal.drift(s.key, s.argv)) is not None
        ]
        if drifted:
            warn("❌ the manifest changed under steps that are already in TOS:")
            for s, rec in drifted:
                warn(f"   {s.key}: ran   {' '.join(rec)}")
                warn(f"   {' ' * len(s.key)}  now   {' '.join(s.argv)}")
            warn(
                "   Put those manifest values back (fix TOS by hand if the first "
                "value was wrong), then resume."
            )
            return 2

    # ---- TOS preflight (both modes, before step 1) ----------------------
    # Fail-closed: an unreadable TOS stops the run. Step 1 cannot be undone,
    # so the real run needs this more than the dry-run does.
    if skip_preflight:
        warn("⚠️  --skip-preflight: TOS inputs NOT verified before writing.")
    else:
        try:
            findings = intake_findings + preflight(
                m, serial or "", done, look or _tos_lookup(), intake=intake
            )
        except PreflightUnavailableError as exc:
            warn(f"❌ TOS preflight could not run: {exc}")
            warn("   Nothing was written. Retry when TOS is reachable.")
            return 1
        errors = [f for f in findings if f.level == "error"]
        # One stream for the whole block, so header and findings stay together.
        out = warn if errors else say
        out("\nTOS preflight:" + ("" if findings else " ok"))
        for f in findings:
            out(f"  {f}")
        if errors:
            warn(
                f"   {len(errors)} preflight error(s) — "
                + (
                    "the real run would refuse."
                    if dry_run
                    else "nothing was written. Fix them and run again."
                )
            )
            return 2

    say(
        f"\n{'Onboarding plan for ' + sid + ':' if dry_run else 'Executing onboarding for ' + sid + ':'}"
    )
    for i, step in enumerate(plan, 1):
        if not step.argv:
            say(f"  {i:2}. {step.title} — {step.note or 'SKIPPED'}")
            continue
        mark = "  [done]" if step.key in done else ""
        say(f"  {i:2}. {step.title}{mark}")
        if step.note:
            say(f"        {step.note}")
        if dry_run and step.key not in done:
            say(f"        → {step.command_line()}")

    if dry_run:
        if not resume:
            pin_path = save_plan(
                sid,
                {
                    "manifest_hash": manifest_hash(args.manifest),
                    "start": start,
                    "provenance": provenance,
                    "serial": serial or "",
                    "position": (
                        [float(m["lat"]), float(m["lon"]), float(m["height"])]
                        if _have_coords(m)
                        else None
                    ),
                    "position_provisional": coords_provisional,
                },
            )
            say(
                f"\n↳ plan pinned: {pin_path} — the real run uses install instant "
                f"{start} as long as the manifest is unchanged"
            )
        say(
            "\n(dry run — no TOS or stations.cfg writes. Re-run with --no-dry-run to apply.)"
        )
        say("\nPost-onboarding (cross-tool) steps:")
        for note in _post_onboarding_notes(m, sid, start, marker):
            say(f"   • {note}")
        return 0

    # ---- Apply: journal first, then each step, stop on first failure ----
    if journal is None:
        journal = Journal(
            station_id=sid,
            start=start,
            serial=serial or "",
            elevation_cutoff=cutoff,
            position=(
                [float(m["lat"]), float(m["lon"]), float(m["height"])]
                if _have_coords(m)
                else None
            ),
            position_provisional=coords_provisional,
        )
        journal.save()
        drop_plan(sid)  # the journal pins the inputs from here on
    for key in mark_done:
        journal.mark_done(key, by_key[key].argv, by_hand=True)
    say(f"↳ journal: {journal.path}")

    if parser is None:
        parser = _build_cfg_parser()
    for i, step in enumerate(plan, 1):
        if not step.argv:
            say(
                f"\n[{i}/{len(plan)}] {step.title} — skipped ({step.note or 'no input'})"
            )
            continue
        if journal.is_done(step.key):
            say(f"\n[{i}/{len(plan)}] {step.title} — done in an earlier run")
            continue
        # The step the last run died in may have half-written: a move-device
        # can join the device and then fail on the vitjun. Re-running it would
        # refuse ("already has an open child"), so detect the join instead.
        if resume and step.key == journal.failed and step.key in INSTALL_STEPS:
            try:
                joined = already_installed(
                    _tos_lookup(), sid, INSTALL_STEPS[step.key], _flag(step.argv)
                )
            except PreflightUnavailableError:
                joined = None
            if joined:
                warn(
                    f"\n⚠️  [{i}/{len(plan)}] {step.title}: the device is already "
                    "joined to the station — the last run got that far. Marking it "
                    "done; check its vitjun and install attributes by hand "
                    f"(receivers cfg history {sid})."
                )
                journal.mark_done(step.key, step.argv)
                continue
        # Re-check an intake right before it creates anything: the plan is
        # minutes old and TOS's index lags new devices.
        if step.key in INTAKE_STEP_KEYS and not skip_preflight:
            subtype = "gnss_receiver" if step.key == "receiver-intake" else "antenna"
            unit = serial if step.key == "receiver-intake" else _flag(step.argv)
            try:
                why = recheck_absent(_tos_lookup(), subtype, unit or "")
            except PreflightUnavailableError as exc:
                why = f"TOS could not be read: {exc}"
            if why:
                warn(f"\n❌ [{i}/{len(plan)}] {step.title}: {why}")
                warn("   Stopped before creating anything for this step.")
                return 2
        # The install visit is POST + GET + PUT: a run that died in it may
        # have left the visit (or an empty one). Never write a second.
        if resume and step.key == "install-visit" and journal.failed == step.key:
            work = INSTALL_VISIT_WORK.format(sid=sid)
            try:
                state, vid = find_install_visit(_tos_lookup(), sid, start, work)
            except PreflightUnavailableError:
                state, vid = None, None
            if state == "done":
                warn(
                    f"\n⚠️  [{i}/{len(plan)}] {step.title}: visit {vid} is already "
                    "in TOS — the last run wrote it. Marking it done."
                )
                journal.mark_done(step.key, step.argv)
                continue
            if state in ("partial", None):
                fix = (
                    f"receivers cfg visit --id {vid} --work '{work}' "
                    f"--participants {_flag(step.argv, '--participants')} --no-dry-run"
                    if vid is not None
                    else f"receivers cfg visit --station {sid} --history id"
                )
                warn(
                    f"\n❌ [{i}/{len(plan)}] {step.title}: "
                    + (
                        f"visit {vid} at {start} has no work text — the last run "
                        "died half-way through writing it."
                        if state == "partial"
                        else "cannot read the station's visits from TOS."
                    )
                    + "\n   Re-running would write a second visit. Check it, then:\n"
                    f"     {fix}\n"
                    f"     receivers cfg onboard-station --manifest {args.manifest} "
                    "--no-dry-run --resume --mark-done install-visit"
                )
                return 1
        say(f"\n{'─' * 60}\n[{i}/{len(plan)}] {step.title}\n{'─' * 60}")
        # Recorded BEFORE the run: a Ctrl-C or dropped SSH mid-verb then
        # resumes exactly like a failure (half-written-install detection).
        journal.mark_failed(step.key)
        if step.runner == "tos":
            rc = _run_tos_station_verb(step.argv)
        else:
            rc = _run_cfg_subverb(parser, step.argv)
        if rc != 0:
            warn(f"❌ step {i} ({step.title}) failed with exit {rc} — stopping.")
            warn(
                "   Steps before this one HAVE been written to TOS. Do not re-run "
                "this manifest from scratch. Fix the failure, then resume:"
            )
            warn(
                f"     receivers cfg onboard-station --manifest {args.manifest} "
                "--no-dry-run --resume"
            )
            warn(
                f"   (journal: {journal.path}). If you finish a step by hand, add "
                f"--mark-done {step.key}. The remaining commands, for reference:"
            )
            for later in plan[i - 1 :]:
                if later.argv and not journal.is_done(later.key):
                    warn(f"     {later.command_line()}")
            return rc
        journal.mark_done(step.key, step.argv)

    journal.mark_complete()
    say(
        f"\n✅ onboarding sequence complete for {sid}. Verify with: receivers cfg history {sid}"
    )
    say("\nPost-onboarding (cross-tool) steps:")
    for note in _post_onboarding_notes(m, sid, start, marker):
        say(f"   • {note}")
    return 0


def _flag(argv: List[str], flag: str = "--serial") -> str:
    """Value following ``flag`` in ``argv`` (``""`` when absent)."""
    try:
        return argv[argv.index(flag) + 1]
    except (ValueError, IndexError):
        return ""
