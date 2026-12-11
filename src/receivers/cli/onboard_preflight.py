"""Read-only TOS preflight for ``cfg onboard-station``.

Runs before step 1 in BOTH modes: a dry-run reports what the real run would
trip over, and the real run refuses to start. Step 1 creates a land site that
cannot be deleted, so every input a later step depends on is checked against
TOS before anything is written:

* the 4-char marker is free in TOS (fresh run), or is the manifest's station
  (resume);
* the receiver serial is absent when it will be intaken, present when the
  manifest says it already is (``receiver.in_tos``), and not installed at
  another station;
* the antenna and radome serials exist under the right subtype, sit in a
  warehouse rather than at a station, and carry the manifest's model;
* the antenna's reference point does not already hold a different value (the
  ARP write is the LAST step — refusing there would come after every join).

Unlike :func:`receivers.cli.onboard_station.clash_check`, a failed TOS lookup
here is a failure, never an empty result: a preflight that degrades to "no
problems found" when TOS is unreachable is no preflight at all.

A device serial TOS does not hold is not an error any more: :func:`plan_intake`
decides, before the plan is built, which devices the run creates. The one
thing it never does is create a device next to a NEAR match — the same serial
spelled differently (case, spacing, separators, leading zeros, an ``SN``
prefix) or the exact serial under another device type. TOS's lookup is an
exact string match, so a near match is how an existing unit looks when the
manifest or TOS has a typo; creating a second one is the expensive mistake.

The router/modem is not checked: ``replace-modem`` creates or reuses the
modem from its own probe, and has its own guards.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Set, Tuple


class PreflightUnavailableError(RuntimeError):
    """TOS could not be read — the preflight cannot vouch for anything."""


@dataclass(frozen=True)
class Finding:
    """One preflight result. ``level`` is ``"error"`` or ``"warn"``."""

    level: str
    text: str

    def __str__(self) -> str:
        icon = "❌" if self.level == "error" else "⚠️ "
        return f"{icon} {self.text}"


#: An open parent join, resolved: (parent id_entity, entity type, display name).
Parent = Tuple[int, str, str]


class Lookup(Protocol):
    """The TOS reads the preflight needs (injectable for tests)."""

    def marker_taken(self, sid: str) -> bool: ...

    def gps_station(self, sid: str) -> Optional[int]: ...

    def entity_name(self, id_entity: int) -> Optional[str]: ...

    def device(self, subtype: str, serial: str) -> Optional[Dict[str, Any]]: ...

    def open_parent(self, id_entity: int) -> Optional[Parent]: ...

    def visits(self, id_entity: int) -> List[Dict[str, Any]]: ...

    def near(self, serial: str) -> List[Tuple[int, str, str]]: ...

    def open_child(self, station_eid: int, subtype: str) -> Optional[int]: ...


def attr(entity: Dict[str, Any], code: str) -> Optional[str]:
    """Currently-open value of ``code`` on an entity payload."""
    from receivers.cfg.operations import _device_attribute

    return _device_attribute(entity, code)


class TosLookup:
    """:class:`Lookup` over a dry-run :class:`TOSWriter` (reads only)."""

    def __init__(self) -> None:
        from tostools.api.tos_writer import TOSWriter

        self._w = TOSWriter(dry_run=True)

    def _get(self, endpoint: str) -> Any:
        try:
            return self._w._request("GET", endpoint)
        except Exception as exc:  # noqa: BLE001 — any read failure is fatal here
            raise PreflightUnavailableError(
                f"TOS read {endpoint} failed: {exc}"
            ) from exc

    #: Station domains ``find_station_by_marker`` searches live.
    _DOMAINS = ("geophysical", "meteorological", "hydrological")

    def marker_taken(self, sid: str) -> bool:
        """Does any station, of any discipline, hold marker ``sid``?

        Not :meth:`TOSWriter.find_station_by_marker`: that one skips a domain
        whose live search errors and falls back to the fuzzy index, which lags
        entity creation — so a TOS hiccup could read a just-taken marker as
        free. Here every live domain search must answer, or the check fails.
        """
        needle = sid.lower()
        for domain in self._DOMAINS:
            try:
                hits = self._w._request(
                    "POST",
                    f"/entity/search/station/{domain}/",
                    data={"code": "marker", "value": needle},
                    _force_send=True,
                )
            except Exception as exc:  # noqa: BLE001
                raise PreflightUnavailableError(
                    f"TOS marker search ({domain}) failed: {exc}"
                ) from exc
            if isinstance(hits, dict):
                hits = hits.get("objects") or []
            for hit in hits if isinstance(hits, list) else []:
                for a in (hit.get("attributes") or []) if isinstance(hit, dict) else []:
                    if (
                        a.get("code") == "marker"
                        and a.get("date_to") is None
                        and str(a.get("value") or "").lower() == needle
                    ):
                        return True
        # Live search says free; the fuzzy index may still know an old one.
        try:
            return self._w.find_station_by_marker(sid) is not None
        except Exception as exc:  # noqa: BLE001
            raise PreflightUnavailableError(f"TOS marker lookup failed: {exc}") from exc

    def gps_station(self, sid: str) -> Optional[int]:
        from tostools.station_kind import gps_station_predicate

        try:
            eid = self._w.find_station_by_marker(sid, predicate=gps_station_predicate())
        except Exception as exc:  # noqa: BLE001
            raise PreflightUnavailableError(
                f"TOS station lookup failed: {exc}"
            ) from exc
        return int(eid) if eid is not None else None

    def entity_name(self, id_entity: int) -> Optional[str]:
        entity = self._get(f"/entity/{int(id_entity)}/")
        return attr(entity, "name") if isinstance(entity, dict) else None

    def device(self, subtype: str, serial: str) -> Optional[Dict[str, Any]]:
        try:
            found = self._w.find_device_by_serial(subtype, serial)
        except Exception as exc:  # noqa: BLE001
            raise PreflightUnavailableError(f"TOS serial search failed: {exc}") from exc
        if not found:
            return None
        # Re-read by id: the search hit is not guaranteed to carry attributes.
        entity = self._get(f"/entity/{int(found['id_entity'])}/")
        return entity if isinstance(entity, dict) else found

    def near(self, serial: str) -> List[Tuple[int, str, str]]:
        """Devices whose serial is ``serial`` up to :func:`canon_serial`.

        ``(id_entity, subtype, stored serial)``, exact matches included (the
        caller drops the one it already found). Read from the same fuzzy
        ``/basic_search/`` the exact lookup uses, keeping every
        ``serial_number`` hit rather than only the distance-0 one.
        """
        want = canon_serial(serial)
        # Both spellings: how the fuzzy index ranks a leading-zero or "SN"
        # variant is not documented, so ask with the raw AND the canonical form.
        hits: List[Any] = []
        for term in dict.fromkeys(t for t in (str(serial), want) if t):
            try:
                got = self._w._request(
                    "POST",
                    "/basic_search/",
                    data={"search_term": term},
                    _force_send=True,
                )
            except Exception as exc:  # noqa: BLE001
                raise PreflightUnavailableError(
                    f"TOS serial search failed: {exc}"
                ) from exc
            hits.extend(got if isinstance(got, list) else [])
        found: List[Tuple[int, str, str]] = []
        seen: Set[int] = set()
        for hit in hits:
            if not isinstance(hit, dict) or hit.get("code") != "serial_number":
                continue
            stored = str(hit.get("value_varchar") or "")
            eid = hit.get("id_lvl_three")
            if not eid or canon_serial(stored) != want or int(eid) in seen:
                continue
            seen.add(int(eid))
            entity = self._get(f"/entity/{int(eid)}/")
            subtype = (
                str(entity.get("code_entity_subtype") or "?")
                if isinstance(entity, dict)
                else "?"
            )
            found.append((int(eid), subtype, stored))
        return found

    def open_child(self, station_eid: int, subtype: str) -> Optional[int]:
        """An open ``subtype`` child of the station (the synthetic-antenna
        resume check: its serial cannot be searched for)."""
        from receivers.cfg.operations import _find_open_child

        try:
            return _find_open_child(self._w, int(station_eid), subtype)
        except Exception as exc:  # noqa: BLE001
            raise PreflightUnavailableError(f"TOS station read failed: {exc}") from exc

    def visits(self, id_entity: int) -> List[Dict[str, Any]]:
        """The entity's vitjun records (flat TOS-UI shape)."""
        found = self._get(f"/maintenances/id_entity/{int(id_entity)}")
        return found if isinstance(found, list) else []

    def open_parent(self, id_entity: int) -> Optional[Parent]:
        history = self._get(f"/entity/parent_history/{int(id_entity)}")
        if not isinstance(history, list):
            return None
        open_joins = [j for j in history if j.get("time_to") is None]
        if not open_joins:
            return None
        join = max(open_joins, key=lambda j: j.get("time_from") or "")
        pid = int(join["id_entity_parent"])
        parent = self._get(f"/entity/{pid}/")
        if not isinstance(parent, dict):
            return (pid, "?", str(pid))
        kind = str(parent.get("entity_type_name_en") or "?")
        name = attr(parent, "name") or attr(parent, "marker") or str(pid)
        return (pid, kind, name)


def _norm(value: Any) -> str:
    return " ".join(str(value).split()).upper()


def canon_serial(value: Any) -> str:
    """A serial with the spelling noise removed, for near-match detection.

    Upper-cased; spaces, ``-``, ``_``, ``/`` and ``.`` dropped; an ``SN``/``S/N``
    prefix dropped; leading zeros dropped. ``"sn 0015"`` and ``"15"`` collide
    on purpose. Only ever used to REFUSE, never to accept a match.
    """
    text = re.sub(r"[\s\-_/.]", "", str(value).upper())
    if text.startswith("SN") and len(text) > 2:
        text = text[2:]
    if not text:
        return ""
    return text.lstrip("0") or "0"


_FUZZY = (
    "TOS's serial search is fuzzy and can miss a device that exists — if you "
    "are sure it does, find its id with `tos station show`/the TOS UI and "
    "check that its serial_number attribute is exactly {serial!r}"
)


#: Antenna attributes the plan writes last: (manifest key, TOS code, step key).
_ANTENNA_ATTRS = (
    ("reference_point", "antenna_reference_point", "antenna-arp"),
    ("cable_type", "cable_type", "antenna-cable-type"),
    ("cable_length", "cable_length", "antenna-cable-length"),
)


def _same(have: Any, want: Any) -> bool:
    """Equal as numbers when both parse, else case/space-insensitive text."""
    try:
        return float(have) == float(want)
    except (TypeError, ValueError):
        return _norm(have) == _norm(want)


def _check_warehoused(
    look: Lookup,
    *,
    what: str,
    subtype: str,
    serial: str,
    model: Optional[str],
    station_eid: Optional[int],
    out: List[Finding],
) -> Optional[Dict[str, Any]]:
    """A device the plan will move: exists, right model, not at a station."""
    dev = look.device(subtype, serial)
    if dev is None:
        out.append(
            Finding(
                "error",
                f"{what} {serial!r}: no {subtype} with that serial in TOS. "
                "Warehouse it first, or fix the manifest. "
                + _FUZZY.format(serial=serial),
            )
        )
        return None
    have = attr(dev, "model")
    if model and not have:
        out.append(
            Finding(
                "warn",
                f"{what} {serial!r} has no model in TOS — cannot check it against "
                f"the manifest's {model!r}",
            )
        )
    if model and have and _norm(have) != _norm(model):
        out.append(
            Finding(
                "error",
                f"{what} {serial!r} is a {have!r} in TOS, manifest says {model!r} "
                "— wrong serial, or wrong model in the manifest",
            )
        )
    parent = look.open_parent(int(dev["id_entity"]))
    if parent is not None:
        pid, kind, name = parent
        if kind == "station":
            if station_eid is not None and pid == station_eid:
                out.append(
                    Finding(
                        "warn",
                        f"{what} {serial!r} is already installed at this station "
                        "(resume will treat its step as done)",
                    )
                )
            else:
                out.append(
                    Finding(
                        "error",
                        f"{what} {serial!r} is installed at station {name} "
                        f"(id {pid}), not in a warehouse — move it out first",
                    )
                )
    return dev


#: What :func:`plan_intake` may decide to create. ``antenna`` / ``radome``
#: are warehouse intakes (real serials, then moved like any stocked unit);
#: ``antenna-station`` is an antenna with no known serial, created straight
#: at the station with the synthetic ``antenna-<STID>-<YYYYMMDD>`` serial —
#: TOS's search cannot find hyphen-and-digit strings, so a synthetic unit
#: could never be moved out of a warehouse by serial.
INTAKE_KINDS = ("receiver", "antenna", "radome", "antenna-station")


def _absent(
    look: Lookup, *, what: str, subtype: str, serial: str, out: List[Finding]
) -> Optional[bool]:
    """``True`` = safe to create, ``False`` = exists, ``None`` = near match."""
    if look.device(subtype, serial) is not None:
        return False
    # Every hit counts, the exact serial included: the exact lookup said no,
    # so an exact hit here means the two searches disagree — refuse, never
    # create beside it.
    near = look.near(serial)
    if not near:
        return True
    seen = "; ".join(f"{st} {stored!r} (id {eid})" for eid, st, stored in near)
    out.append(
        Finding(
            "error",
            f"{what} {serial!r} is not in TOS as a {subtype}, but TOS has {seen}. "
            "Did you mean that one? Fix the serial in the manifest (or in TOS) — "
            "the onboarding will not create a second unit next to a near match",
        )
    )
    return None


def recheck_absent(look: Lookup, subtype: str, serial: str) -> Optional[str]:
    """Just before an intake step runs: is the serial STILL absent?

    The plan was decided minutes earlier and TOS's index lags new devices, so
    a unit somebody registered in between must stop the run, not be
    duplicated. Returns the reason to stop, or ``None`` to go ahead.
    """
    out: List[Finding] = []
    absent = _absent(look, what=subtype, subtype=subtype, serial=serial, out=out)
    if absent:
        return None
    if out:
        return out[0].text
    return (
        f"{subtype} {serial!r} is in TOS now but was not when the plan was made — "
        "somebody registered it meanwhile. Re-run (it will be moved, not taken in)"
    )


def plan_intake(
    m: Dict[str, Any],
    serial: str,
    done: Set[str],
    look: Lookup,
) -> Tuple[Set[str], List[Finding]]:
    """Decide which devices the run creates (see :data:`INTAKE_KINDS`).

    Runs BEFORE the plan is built, since the plan's steps depend on it. A
    device whose intake step is already journaled stays in the set, so its
    step keeps showing as done on resume.

    Raises:
        PreflightUnavailableError: a TOS read failed.
    """
    out: List[Finding] = []
    intake: Set[str] = set()
    rx = m.get("receiver") or {}
    ant = m.get("antenna") or {}

    if serial and "receiver-install" not in done:
        if "receiver-intake" in done:
            intake.add("receiver")
        else:
            absent = _absent(
                look, what="receiver", subtype="gnss_receiver", serial=serial, out=out
            )
            if absent and rx.get("in_tos"):
                out.append(
                    Finding(
                        "error",
                        f"manifest says receiver.in_tos but no gnss_receiver "
                        f"{serial!r} is in TOS — drop in_tos to have it taken in, "
                        "or find the unit TOS holds",
                    )
                )
            elif absent:
                intake.add("receiver")

    ant_serial = str(ant.get("serial") or "").strip()
    radome = (ant.get("radome") or "").strip()
    has_radome = bool(radome) and radome.upper() != "NONE"
    radome_serial = str(ant.get("radome_serial") or "").strip()

    if not ant_serial and ant.get("model"):
        intake.add("antenna-station")
        # A radome with a known serial is moved if TOS has it; otherwise
        # add-antenna creates it beside the antenna (synthetic when no serial).
        if (
            has_radome
            and "antenna-install" not in done
            and "radome-install" not in done
        ):
            if not radome_serial:
                intake.add("radome")
            else:
                absent = _absent(
                    look, what="radome", subtype="radome", serial=radome_serial, out=out
                )
                if absent:
                    intake.add("radome")
        return intake, out

    if ant_serial and "antenna-install" not in done:
        if "antenna-intake" in done:
            intake.add("antenna")
        else:
            absent = _absent(
                look, what="antenna", subtype="antenna", serial=ant_serial, out=out
            )
            if absent:
                intake.add("antenna")
    if (
        has_radome
        and radome_serial
        and "radome-install" not in done
        and "antenna-intake" not in done
    ):
        absent = _absent(
            look, what="radome", subtype="radome", serial=radome_serial, out=out
        )
        if absent and "antenna" in intake:
            intake.add("radome")  # taken in together with its antenna
        elif absent:
            out.append(
                Finding(
                    "error",
                    f"radome {radome_serial!r} is not in TOS but its antenna "
                    f"{ant_serial!r} is — there is no radome-only intake. Register "
                    "it in TOS first (TOS UI), or fix the serial in the manifest",
                )
            )
    return intake, out


def preflight(
    m: Dict[str, Any],
    serial: str,
    done: Set[str],
    look: Lookup,
    intake: Optional[Set[str]] = None,
) -> List[Finding]:
    """Check the manifest's TOS inputs. ``done`` = step keys already written.

    Raises:
        PreflightUnavailableError: a TOS read failed.
    """
    out: List[Finding] = []
    sid = str(m["station_id"]).upper()
    rx = m.get("receiver") or {}
    ant = m.get("antenna") or {}

    # -- the station itself -------------------------------------------------
    station_eid: Optional[int] = None
    if "station" in done:
        station_eid = look.gps_station(sid)
        if station_eid is None:
            out.append(
                Finding(
                    "error",
                    f"the journal says step 1 created {sid}, but TOS has no GPS "
                    "station with that marker — wrong journal, or the station "
                    "is not indexed yet; do not resume until it is found",
                )
            )
        else:
            name = look.entity_name(station_eid)
            if name is not None and _norm(name) != _norm(m["name"]):
                out.append(
                    Finding(
                        "error",
                        f"TOS station {sid} is named {name!r}, the manifest says "
                        f"{m['name']!r} — this journal belongs to another station",
                    )
                )
    elif look.marker_taken(sid):
        out.append(
            Finding(
                "error",
                f"marker {sid} already exists in TOS. If a previous onboarding "
                "run created it, resume that run with --resume (and "
                "--mark-done station once its stations.cfg section exists)",
            )
        )

    # -- receiver -----------------------------------------------------------
    if intake is None:  # legacy callers: the receiver is taken in unless in_tos
        intake = set() if rx.get("in_tos") else {"receiver"}
    if serial and "receiver-install" not in done:
        intake_pending = "receiver" in intake and "receiver-intake" not in done
        if intake_pending:
            if look.device("gnss_receiver", serial) is not None:
                out.append(
                    Finding(
                        "error",
                        f"receiver {serial!r} is already in TOS — add-receiver "
                        "would refuse. Set `receiver.in_tos: true` in the manifest",
                    )
                )
        else:
            _check_warehoused(
                look,
                what="receiver",
                subtype="gnss_receiver",
                serial=serial,
                model=None,
                station_eid=station_eid,
                out=out,
            )

    # -- antenna + radome ---------------------------------------------------
    ant_created = bool({"antenna", "antenna-station"} & intake)
    if ant.get("serial") and "antenna-install" not in done and not ant_created:
        dev = _check_warehoused(
            look,
            what="antenna",
            subtype="antenna",
            serial=str(ant["serial"]),
            model=ant.get("model"),
            station_eid=station_eid,
            out=out,
        )
        # The antenna attribute writes run LAST, after every join; set-attr
        # refuses a value that differs from one already recorded, so find
        # that now instead.
        for key, code, step in _ANTENNA_ATTRS:
            want = ant.get(key)
            if dev is None or want in (None, "") or step in done:
                continue
            have = attr(dev, code)
            if have and not _same(have, want):
                out.append(
                    Finding(
                        "error",
                        f"antenna {ant['serial']!r} already has {code} {have!r}, "
                        f"manifest says {want!r} — that write would refuse as the "
                        "LAST step, after every device is joined. Fix one of them now",
                    )
                )
    radome = (ant.get("radome") or "").strip()
    if (
        radome
        and radome.upper() != "NONE"
        and ant.get("radome_serial")
        and "radome-install" not in done
        and "radome" not in intake
    ):
        _check_warehoused(
            look,
            what="radome",
            subtype="radome",
            serial=str(ant["radome_serial"]),
            model=radome,
            station_eid=station_eid,
            out=out,
        )

    return out


#: Plan steps that move an existing device to the station, by journal key.
INSTALL_STEPS = {
    "receiver-install": "gnss_receiver",
    "antenna-install": "antenna",
    "radome-install": "radome",
}


def already_installed(
    look: Lookup, sid: str, subtype: str, serial: str
) -> Optional[bool]:
    """Is ``serial`` open-joined to station ``sid``? ``None`` = cannot tell.

    No serial (an antenna created at the station with a synthetic one, which
    the search cannot find): does the station have an open ``subtype`` child?
    """
    station_eid = look.gps_station(sid)
    if not serial:
        if station_eid is None:
            return None
        return look.open_child(station_eid, subtype) is not None
    dev = look.device(subtype, serial)
    if station_eid is None or dev is None:
        return None
    parent = look.open_parent(int(dev["id_entity"]))
    return parent is not None and parent[0] == station_eid


def find_install_visit(
    look: Lookup, sid: str, start: str, work: str
) -> Tuple[Optional[str], Optional[int]]:
    """State of the install visit in TOS: ``(state, id_maintenance)``.

    ``add_maintenance_visit`` is POST + GET + PUT, so a run that died part-way
    can leave a visit behind. ``state`` is:

    * ``"done"``    — a visit at ``start`` with this work text exists;
    * ``"partial"`` — a visit at ``start`` with NO work text (the POST landed,
      the PUT did not) — never re-run blindly, that makes a second visit;
    * ``"absent"``  — nothing at the instant;
    * ``None``      — cannot tell (station not found).

    A bare-date ``start`` is noon, as ``cfg visit`` stores it.
    """
    station_eid = look.gps_station(sid)
    if station_eid is None:
        return None, None
    want = (start if "T" in start else f"{start}T12:00:00")[:19]
    partial: Optional[int] = None
    for v in look.visits(station_eid):
        if str(v.get("start_time") or "")[:19] != want:
            continue
        text = (v.get("work") or "").strip()
        if text == work:
            return "done", v.get("id")
        if not text and partial is None:
            partial = v.get("id")
    if partial is not None:
        return "partial", partial
    return "absent", None
