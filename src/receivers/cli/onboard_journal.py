"""Resume journal for ``cfg onboard-station``.

A greenfield onboarding writes to TOS step by step, and step 1 (the land site +
station) cannot be undone. A run that stops half-way therefore cannot simply be
re-run: the clash check now sees the station and the intake verbs refuse their
own earlier writes. The journal makes the run resumable:

* it pins the **inputs** the first run resolved — the install instant, the
  probed receiver serial and the position written in step 1 — so a resumed run
  dates the remaining devices with the SAME instant (re-deriving it from
  receiver uptime would split the TOS session);
* it records every step that finished, with the argv it ran, so a resume skips
  exactly those and refuses when the manifest was edited under a written step;
* it records the step that failed, so a resume can check whether that step
  half-wrote before running it again.

Location: ``$XDG_CACHE_HOME/gps_receivers/onboard/<SID>.json`` (default
``~/.cache``). Written atomically after every step.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

JOURNAL_VERSION = 1

#: Flags that differ between a dry-run and an apply run of the same step.
_MODE_FLAGS = ("--no-dry-run",)


def journal_dir() -> Path:
    """``$XDG_CACHE_HOME/gps_receivers/onboard`` (``~/.cache`` when unset)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "gps_receivers" / "onboard"


def journal_path(station_id: str) -> Path:
    return journal_dir() / f"{station_id.upper()}.json"


def comparable_argv(argv: List[str]) -> List[str]:
    """``argv`` without the dry-run/apply mode flag."""
    return [a for a in argv if a not in _MODE_FLAGS]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Journal:
    """One station's onboarding progress. See the module docstring."""

    station_id: str
    start: str
    serial: str = ""
    position: Optional[List[float]] = None
    #: True when ``position`` is a receiver fix, not a survey. Optional with a
    #: default so journals written before it existed still load.
    position_provisional: bool = False
    #: Probed receiver tracking mask (deg); None = not probed.
    elevation_cutoff: Optional[float] = None
    #: step key → {"argv": [...], "at": iso, "by_hand": bool}
    completed: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    failed: Optional[str] = None
    complete: bool = False
    created: str = field(default_factory=_now)
    version: int = JOURNAL_VERSION

    # -- persistence -----------------------------------------------------

    @property
    def path(self) -> Path:
        return journal_path(self.station_id)

    @classmethod
    def load(cls, station_id: str) -> Optional[Journal]:
        """Read the station's journal; ``None`` when there is none.

        Raises:
            ValueError: the file exists but is unreadable or from another
                journal version — never guess at a half-understood journal.
        """
        path = journal_path(station_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"unreadable onboarding journal {path}: {exc}") from exc
        if data.get("version") != JOURNAL_VERSION:
            raise ValueError(
                f"onboarding journal {path} is version {data.get('version')!r}, "
                f"expected {JOURNAL_VERSION}"
            )
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self) -> None:
        """Atomic write (temp file + rename): a crash never truncates it."""
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(self), fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # -- progress --------------------------------------------------------

    def is_done(self, key: str) -> bool:
        return key in self.completed

    def mark_done(self, key: str, argv: List[str], *, by_hand: bool = False) -> None:
        self.completed[key] = {
            "argv": comparable_argv(argv),
            "at": _now(),
            "by_hand": by_hand,
        }
        if self.failed == key:
            self.failed = None
        self.save()

    def mark_failed(self, key: str) -> None:
        self.failed = key
        self.save()

    def mark_complete(self) -> None:
        self.complete = True
        self.failed = None
        self.save()

    def drift(self, key: str, argv: List[str]) -> Optional[List[str]]:
        """The recorded argv when a done step would now run differently.

        ``None`` when the step is not done, was finished by hand (no argv to
        compare), or would run identically.
        """
        rec = self.completed.get(key)
        if rec is None or rec.get("by_hand"):
            return None
        recorded = list(rec.get("argv") or [])
        return recorded if recorded != comparable_argv(argv) else None


# ---------------------------------------------------------------------------
# Dry-run plan pin
# ---------------------------------------------------------------------------
#
# The journal pins inputs once an APPLY run has started. The plan pin covers the
# gap before that: on SVHC (2026-12-10) the dry-run derived the install instant
# from uptime as 14:34:11, the real run re-derived it as 14:34:12, and the
# operator — told the dry-run's value — dated the router and SIM a second off
# the rest. The dry-run now saves what it resolved; the real run reuses it when
# the manifest is unchanged, and refuses when the receiver has rebooted since.

#: Max |uptime-derived instant − pinned instant| before we call it a reboot.
PIN_TOLERANCE_S = 10


def plan_path(station_id: str) -> Path:
    return journal_dir() / f"{station_id.upper()}.plan.json"


def manifest_hash(path: str) -> str:
    import hashlib

    return hashlib.sha256(Path(path).expanduser().read_bytes()).hexdigest()


def save_plan(station_id: str, pin: Dict[str, Any]) -> Path:
    """Atomically write the dry-run's resolved inputs; returns the path."""
    path = plan_path(station_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({**pin, "created": _now()}, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def load_plan(station_id: str) -> Optional[Dict[str, Any]]:
    """The saved pin, or ``None`` when absent or unreadable (never fatal)."""
    path = plan_path(station_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def drop_plan(station_id: str) -> None:
    plan_path(station_id).unlink(missing_ok=True)
