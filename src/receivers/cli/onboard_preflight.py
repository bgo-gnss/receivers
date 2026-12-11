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

The router/modem is not checked: ``replace-modem`` creates or reuses the
modem from its own probe, and has its own guards.
"""

from __future__ import annotations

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


def preflight(
    m: Dict[str, Any],
    serial: str,
    done: Set[str],
    look: Lookup,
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
    if serial and "receiver-install" not in done:
        intake_pending = not rx.get("in_tos") and "receiver-intake" not in done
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
    if ant.get("serial") and "antenna-install" not in done:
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
    """Is ``serial`` open-joined to station ``sid``? ``None`` = cannot tell."""
    station_eid = look.gps_station(sid)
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
