"""When a health check *looked*, as opposed to when its sample is *from*.

The two differ only for an SBF-sourced sample: when the live TCP read fails,
the PolaRX5 check decodes the newest local status file and re-stamps the
record with that file's epoch (``_apply_extraction_metadata``, todo #169), so
the block tables do not show an old voltage as a fresh one.

The verdict rows must not follow it. ``block_health_summary``,
``block_ping_status`` and ``block_port_status`` describe the check itself
("was the station reachable, and what did we conclude"). Stamped with the
file epoch, every check of an unreachable station upserted onto the same old
row, so nothing new appeared and the last live row stayed on top. SVIE on
2026-12-06 read "healthy" in Grafana for 20 hours while unreachable, with its
failed pings filed under 02:59.
"""

from typing import Any, Dict


def check_time(health_data: Dict[str, Any]) -> Any:
    """Return the moment the check ran, falling back to the record timestamp.

    ``extraction_metadata.extraction_time`` keeps the real read time when the
    sample was re-stamped; on the live path it equals ``timestamp`` anyway.
    The value is returned unparsed, for each writer's own timestamp parser.
    """
    meta = health_data.get("extraction_metadata")
    if isinstance(meta, dict) and meta.get("extraction_time"):
        return meta["extraction_time"]
    return health_data.get("timestamp")
