"""Per-station voltage thresholds for stations whose receiver sees a reduced supply.

Some stations power the receiver down a long cable, or through other equipment.
At those stations the receiver's PowerStatus reading is the supply voltage minus a
steady drop, and the fleet ``power_type`` thresholds (``database.cfg [voltage_*]``)
misjudge it. SVIN is the first case: a 200 m cable plus a Campbell CR6 in the feed
put the receiver about 1.38 V below the battery.

Three optional ``stations.cfg`` keys describe such a station::

    [SVIN]
    voltage_thresholds = 10.2, 10.6, 13.6, 14.6   # crit_low, warn_low, warn_high, crit_high
    voltage_offset     = 1.38                     # supply V = receiver V + offset
    voltage_basis      = cable-corrected; field readings 2026-12-10 (vitjun 6022) + CR6

* ``voltage_thresholds`` is required for an override. It is judged against the
  value the **receiver reports**, not the supply voltage.
* ``voltage_offset`` is used only for display (``battery_equiv_voltage``). It does
  not change the status.
* ``voltage_basis`` is free text saying where the numbers come from. It is shown
  next to the voltage so nobody reads the receiver value as the battery voltage.

``parse_voltage_override`` returns ``None`` when ``voltage_thresholds`` is absent,
and raises ``ValueError`` for a malformed value. Callers log the error and fall
back to the fleet thresholds.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

THRESHOLD_KEYS = ("critical_low", "warning_low", "warning_high", "critical_high")


@dataclass(frozen=True)
class StationVoltageOverride:
    """Station-specific receiver-side voltage thresholds plus supply offset."""

    critical_low: float
    warning_low: float
    warning_high: float
    critical_high: float
    offset: float = 0.0
    basis: str = ""

    def battery_equivalent(self, receiver_voltage: Optional[float]) -> Optional[float]:
        """Estimated supply/battery voltage for a receiver reading."""
        if receiver_voltage is None:
            return None
        return round(receiver_voltage + self.offset, 3)

    def as_dict(self) -> dict[str, Any]:
        return {
            "critical_low": self.critical_low,
            "warning_low": self.warning_low,
            "warning_high": self.warning_high,
            "critical_high": self.critical_high,
            "offset": self.offset,
            "basis": self.basis,
        }


def _float(value: Any, key: str) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key}: not a number: {value!r}") from exc


def parse_voltage_override(
    station_cfg: Optional[Mapping[str, Any]],
) -> Optional[StationVoltageOverride]:
    """Build the override from a station config mapping (raw stations.cfg keys)."""
    if not station_cfg:
        return None
    raw = station_cfg.get("voltage_thresholds")
    if raw is None or str(raw).strip() == "":
        return None

    parts = [p for p in str(raw).replace(";", ",").split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(
            f"voltage_thresholds needs 4 values "
            f"(critical_low, warning_low, warning_high, critical_high), got {raw!r}"
        )
    values = [_float(p, "voltage_thresholds") for p in parts]
    if not all(a < b for a, b in zip(values, values[1:])):
        raise ValueError(f"voltage_thresholds must be strictly ascending, got {raw!r}")

    offset_raw = station_cfg.get("voltage_offset")
    offset = (
        0.0
        if offset_raw is None or str(offset_raw).strip() == ""
        else _float(offset_raw, "voltage_offset")
    )
    basis = str(station_cfg.get("voltage_basis") or "").strip()
    crit_low, warn_low, warn_high, crit_high = values
    return StationVoltageOverride(
        crit_low, warn_low, warn_high, crit_high, offset=offset, basis=basis
    )


def load_station_voltage_override(station_id: str) -> Optional[StationVoltageOverride]:
    """Read and parse the override for ``station_id``; ``None`` if absent or invalid."""
    try:
        from ..config_utils import get_station_config

        cfg = get_station_config(station_id, silent=True)
    except Exception as exc:  # noqa: BLE001 — config is supplementary here
        logger.debug(f"{station_id}: could not load station config: {exc}")
        return None
    return safe_parse_voltage_override(cfg, station_id)


def safe_parse_voltage_override(
    station_cfg: Optional[Mapping[str, Any]], station_id: str = ""
) -> Optional[StationVoltageOverride]:
    """``parse_voltage_override`` that logs a malformed value instead of raising."""
    try:
        return parse_voltage_override(station_cfg)
    except ValueError as exc:
        logger.error(
            f"{station_id}: invalid voltage override in stations.cfg ({exc}); "
            "using fleet power_type thresholds"
        )
        return None


def annotate_power_metric(
    health: dict, override: Optional[StationVoltageOverride]
) -> None:
    """Mark the health dict's power metric as judged by station-specific thresholds.

    Adds ``battery_equiv_voltage``, ``voltage_offset``, ``voltage_basis`` and
    ``thresholds_source='station'`` to ``health['metrics']['power']``. No-op without
    an override or a power metric.
    """
    if override is None:
        return
    power = (health.get("metrics") or {}).get("power")
    if not isinstance(power, dict):
        return
    power["thresholds_source"] = "station"
    power["thresholds"] = {k: getattr(override, k) for k in THRESHOLD_KEYS}
    power["voltage_offset"] = override.offset
    power["voltage_basis"] = override.basis
    power["battery_equiv_voltage"] = override.battery_equivalent(power.get("voltage"))
