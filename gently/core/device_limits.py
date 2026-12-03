"""The bounds the devices hold themselves to, where the rig has set its own.

WHAT THIS REPLACES

Each bound was a constant in the device's module: the SPIM head's floor, the
focus stage's range, each laser line's power. Changing one meant editing
source and restarting, so a bound found wrong at the bench stayed wrong until
someone who could do that was there.

The constants are still in the device modules and are still what a device
uses. This file holds only what the rig has changed: a device asks
``get(key, its_constant)`` at every move, and gets its constant back unless
an operator has set another bound.

WHY A FILE IN THE STORAGE ROOT

The bounds are checked in the device layer and set from the web app, two
processes. Both read `<storage root>/config/device_limits.yaml`, as both read
the XY region beside it (`xy_region.py`, which says why not a path relative
to where a process was started). A device re-reads the file when it has
changed on disk, so a bound set from the page binds the next move with no
restart.

NOTHING IS OVERWRITTEN

Setting a bound appends the one it replaced, with who set it and when.

AN UNREADABLE FILE IS THE CONSTANTS

Never raises on read. The constants are the bounds the code was verified
with; a file that cannot be read must not leave a device with none.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from gently.settings import settings

logger = logging.getLogger(__name__)

MAX_HISTORY = 200

# What was last read, and the file's mtime when it was: a device asks at
# every move, and a stat is all that costs while nothing has changed.
_cache: dict[str, Any] = {"path": None, "mtime": None, "doc": {}}


def limits_path() -> Path:
    """`<storage root>/config/device_limits.yaml`."""
    return settings.storage.base_path / "config" / "device_limits.yaml"


def _read() -> dict[str, Any]:
    path = limits_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _cache.update(path=path, mtime=None, doc={})
        return {}
    if _cache["path"] == path and _cache["mtime"] == mtime:
        doc: dict[str, Any] = _cache["doc"]
        return doc
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        doc = raw if isinstance(raw, dict) else {}
    except Exception:
        logger.exception("Could not read %s — the devices keep their own bounds", path)
        doc = {}
    _cache.update(path=path, mtime=mtime, doc=doc)
    return doc


def _pair(raw: Any) -> tuple[float, float] | None:
    try:
        lo, hi = float(raw["lo"]), float(raw["hi"])
    except (KeyError, TypeError, ValueError):
        return None
    return (lo, hi) if math.isfinite(lo) and math.isfinite(hi) and lo < hi else None


def get(key: str, default: tuple[float, float]) -> tuple[float, float]:
    """The bound for `key`: the rig's where one is set and readable, else `default`."""
    entry = (_read().get("current") or {}).get(key)
    if entry is None:
        return default
    pair = _pair(entry)
    if pair is None:
        logger.warning("Unreadable bound for %s, keeping %s: %r", key, default, entry)
        return default
    return pair


def entry(key: str) -> dict[str, Any] | None:
    """The rig's own bound for `key` with who set it and when, or None."""
    raw = (_read().get("current") or {}).get(key)
    return dict(raw) if isinstance(raw, dict) and _pair(raw) else None


def history() -> list[dict[str, Any]]:
    """Every change, oldest first: {key, lo, hi, was_lo, was_hi, by, set_at}."""
    hist = _read().get("history")
    return [h for h in hist if isinstance(h, dict)] if isinstance(hist, list) else []


def apply(
    key: str,
    lo: float,
    hi: float,
    *,
    was: tuple[float, float],
    by: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Make [lo, hi] the bound for `key`, keeping what it replaced (`was`).

    Raises ValueError for a bound that is not two finite numbers, low then
    high, and OSError if the file cannot be written: a bound the page says is
    set and the device does not hold is worse than a refusal.
    """
    lo, hi = float(lo), float(hi)
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError("a bound is two finite numbers")
    if lo >= hi:
        raise ValueError(f"the low bound ({lo:g}) must be below the high bound ({hi:g})")
    doc = dict(_read())
    current = dict(doc.get("current") or {})
    hist = list(doc.get("history") or [])
    set_at = (now or datetime.now()).isoformat(timespec="seconds")
    current[key] = {"lo": lo, "hi": hi, "by": by, "set_at": set_at}
    change = {
        "key": key,
        "lo": lo,
        "hi": hi,
        "was_lo": float(was[0]),
        "was_hi": float(was[1]),
        "by": by,
        "set_at": set_at,
    }
    hist.append(change)
    path = limits_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {"current": current, "history": hist[-MAX_HISTORY:]},
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    _cache.update(path=None, mtime=None, doc={})
    logger.warning(
        "Device bound %s set to [%g, %g] (was [%g, %g]) by %s", key, lo, hi, was[0], was[1], by
    )
    return change
