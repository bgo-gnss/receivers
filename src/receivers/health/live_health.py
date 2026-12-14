"""Live health data gathering — composable function for status + health commands.

Extracts the comprehensive health check logic (receiver status, file checks,
NTRIP/RTK checks) into a reusable function used by both ``cmd_health`` (live mode)
and ``cmd_status`` (thin wrapper).
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def _recalculate_overall_status(statuses: List[str]) -> str:
    """Recompute overall status from a list of individual metric statuses."""
    if not statuses:
        return "unknown"
    if "critical" in statuses:
        return "critical"
    if "warning" in statuses:
        return "warning"
    if all(s == "ok" for s in statuses if s != "unknown"):
        return "healthy"
    return "unknown"


def gather_comprehensive_health(
    station_id: str,
    station_config: Dict[str, Any],
    receiver,
    include_files: bool = True,
    include_ntrip: bool = True,
) -> Dict[str, Any]:
    """Gather all live health data: receiver metrics + file status + NTRIP.

    Args:
        station_id: Station identifier (uppercase).
        station_config: Station configuration dictionary.
        receiver: Receiver instance (from create_receiver).
        include_files: Include archive file system checks.
        include_ntrip: Include NTRIP/RTK stream health checks.

    Returns:
        Health dictionary enriched with file_status, processing_24hr, and rtk keys.
    """
    # Base health from receiver (TCP/FTP probes, metrics extraction)
    health = receiver.get_health_status()

    # Inject power_type from station config (used by db_writer for Grafana filtering)
    power_type = station_config.get("power_type", "battery")
    health["power_type"] = power_type

    # Station-specific voltage thresholds (stations.cfg voltage_thresholds): the
    # extractor already judged the voltage with them; label the power metric so
    # the output says the limits are station-specific and shows the supply-side
    # (battery-equivalent) voltage next to the receiver reading.
    from .voltage_override import annotate_power_metric, safe_parse_voltage_override

    voltage_override = safe_parse_voltage_override(station_config, station_id)
    annotate_power_metric(health, voltage_override)

    # For mains-powered stations, voltage thresholds don't apply —
    # override voltage status to "ok" so it doesn't trigger alerts.
    # An explicit station override takes precedence over this blanket rule.
    if power_type == "mains" and voltage_override is None:
        metrics = health.get("metrics", {})
        power = metrics.get("power")
        if isinstance(power, dict) and "voltage" in power:
            if power.get("status") not in ("ok",):
                old_status = power.get("status")
                power["status"] = "ok"
                logger.debug(
                    f"Mains-powered {station_id}: voltage status {old_status} -> ok"
                )
                # Recalculate overall_status since we changed a metric
                existing = []
                for key, val in metrics.items():
                    if isinstance(val, dict) and "status" in val and key != "ports":
                        s = val["status"]
                        if s in ("ok", "warning", "critical"):
                            existing.append(s)
                health["overall_status"] = _recalculate_overall_status(existing)
                summary = health.get("status_summary", {})
                summary["healthy"] = sum(1 for s in existing if s == "ok")
                summary["warning"] = sum(1 for s in existing if s == "warning")
                summary["critical"] = sum(1 for s in existing if s == "critical")
                health["status_summary"] = summary

    # NTRIP / RTK checks
    if include_ntrip:
        try:
            from ..config.receivers_config import ReceiversConfig
            from ..monitoring.ntrip_client import check_ntrip_status

            receivers_cfg = ReceiversConfig()
            ntrip_status = check_ntrip_status(station_id, receivers_cfg, station_config)
            if ntrip_status:
                health["rtk"] = {
                    "status": ntrip_status.overall_status,
                    "message": ntrip_status.message,
                    "host": ntrip_status.host,
                    "mountpoints": [
                        {
                            "name": mp.mountpoint,
                            "active": mp.is_active,
                            "data_rate": mp.data_rate_bps,
                            "error": mp.error_message,
                        }
                        for mp in ntrip_status.mountpoints
                    ],
                }

                # Bridge caster NTRIP result to metrics so db_writer persists it.
                # The caster check is the authoritative source — if the mountpoint
                # is live on ntrcaster.vedur.is, the RTK service is working.
                # This overrides any receiver-provided data (PolaRX5 SBF blocks
                # show the receiver's outbound connection, but the caster is what
                # downstream services actually consume).
                metrics = health.setdefault("metrics", {})
                if ntrip_status.mountpoints:
                    mp = ntrip_status.mountpoints[0]

                    # Determine NTRIP metric status based on caster result
                    # and station-level ntrip_importance setting.
                    #   critical — station must stream RTK; down → overall CRITICAL
                    #   normal   — NTRIP expected; down → overall WARNING
                    #   none     — no NTRIP expected; not-found → "inactive" (no impact)
                    # Per-station override, falling back to [ntrip_defaults]
                    # importance in receivers.cfg, then hardcoded "none".
                    default_importance = receivers_cfg.config.get(
                        "ntrip_defaults", "importance", fallback="none"
                    )
                    importance = (
                        station_config.get("ntrip_importance")
                        or default_importance
                        or "none"
                    ).lower()

                    if mp.is_active:
                        status_str = "connected"
                    elif mp.error_message and "not found" in mp.error_message.lower():
                        # Mountpoint doesn't exist on the caster.
                        if importance == "critical":
                            status_str = "critical"
                        elif importance == "normal":
                            status_str = "warning"
                        else:
                            status_str = "inactive"
                    else:
                        # Real connectivity / auth error.
                        if importance == "critical":
                            status_str = "critical"
                        elif importance == "normal":
                            status_str = "warning"
                        else:
                            status_str = "error"

                    metrics["ntrip_server"] = {
                        "cd_index": mp.mountpoint,
                        "status": status_str,
                        "error_code": mp.error_message,
                    }

                    # Recalculate overall_status when NTRIP importance
                    # can affect it (critical or normal).
                    if (
                        importance in ("critical", "normal")
                        and status_str != "connected"
                    ):
                        # Collect existing metric statuses and append the NTRIP one.
                        existing = []
                        for key, val in metrics.items():
                            if (
                                isinstance(val, dict)
                                and "status" in val
                                and key != "ports"
                            ):
                                s = val["status"]
                                if s in ("ok", "warning", "critical"):
                                    existing.append(s)
                        new_overall = _recalculate_overall_status(existing)
                        health["overall_status"] = new_overall

                        # Update status_summary counts
                        summary = health.get("status_summary", {})
                        summary["healthy"] = sum(1 for s in existing if s == "ok")
                        summary["warning"] = sum(1 for s in existing if s == "warning")
                        summary["critical"] = sum(
                            1 for s in existing if s == "critical"
                        )
                        health["status_summary"] = summary

        except Exception as e:
            logger.debug(f"RTK status check skipped for {station_id}: {e}")

    # File system checks
    if include_files:
        try:
            from ..health.file_tracker import (
                ArchiveFileChecker,
                ProcessingStatusChecker,
            )

            checker = ArchiveFileChecker()
            health["file_status"] = {}

            # Check daily files (15s_24hr)
            stats = checker.check_file_status(station_id, "15s_24hr", days_back=7)
            if stats:
                health["file_status"]["15s_24hr"] = stats

            # Check hourly files (1Hz_1hr)
            stats = checker.check_file_status(station_id, "1Hz_1hr", days_back=1)
            if stats and stats.get("files_found", 0) > 0:
                health["file_status"]["1Hz_1hr"] = stats

            # Check RINEX files if directory exists
            stats = checker.check_file_status(station_id, "15s_24hr_rinex", days_back=7)
            if stats and stats.get("dir_exists", False):
                health["file_status"]["15s_24hr_rinex"] = stats

            stats = checker.check_file_status(station_id, "1Hz_1hr_rinex", days_back=1)
            if (
                stats
                and stats.get("dir_exists", False)
                and stats.get("files_found", 0) > 0
            ):
                health["file_status"]["1Hz_1hr_rinex"] = stats

            # Check high-rate files if directory exists
            stats = checker.check_file_status(station_id, "20Hz_1hr", days_back=1)
            if (
                stats
                and stats.get("dir_exists", False)
                and stats.get("files_found", 0) > 0
            ):
                health["file_status"]["20Hz_1hr"] = stats

            stats = checker.check_file_status(station_id, "50Hz_1hr", days_back=1)
            if (
                stats
                and stats.get("dir_exists", False)
                and stats.get("files_found", 0) > 0
            ):
                health["file_status"]["50Hz_1hr"] = stats

            # Check archive status from file_tracking database
            proc_checker = ProcessingStatusChecker()
            archive_result = proc_checker.check_archive_status(station_id)
            if archive_result.get("has_data", False):
                health["archive_status"] = archive_result

            # Check 24hr GAMIT timeseries (production processing)
            proc_result = proc_checker.check_24hr_processing(station_id)
            if proc_result.get("file_exists", False):
                health["processing_24hr"] = proc_result

        except Exception as e:
            logger.debug(f"File status checks skipped for {station_id}: {e}")

    return health
