"""What an image's sidecar has to say, and the check that it says it.

A sidecar used to record what the plan asked for. Where the plan asked for
nothing the device used the setting it had, and the sidecar wrote null: a
month of brightfield frames with no exposure, volumes with no laser power.
So two things live here:

``read_back``  asks the devices what they are set to as an image is taken;
               the capture files it under ``as_read`` beside what was asked.
``missing``    names what a sidecar still does not say. The store calls it
               on every sidecar it writes (``note_missing``) and the audit
               (``tools/audit_image_metadata.py``) on those already on disk.
"""

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

LASER_LINES = (405, 488, 561, 637)


async def _ask(client: Any, method: str, *args: Any) -> dict:
    """One device read. Never raises: an image is not lost for its metadata."""
    fn = getattr(client, method, None)
    if fn is None:
        return {}
    try:
        got = await asyncio.wait_for(fn(*args), timeout=5)
    except Exception as exc:
        logger.debug("%s%r not readable: %s", method, args, exc)
        return {}
    return got if isinstance(got, dict) and got.get("success") is not False else {}


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


async def read_back(
    client: Any, *, camera: bool = False, led: bool = False, lasers: bool = False
) -> dict:
    """What the devices report, for an image's ``as_read``. A read that fails
    is left out, and ``missing`` then says so."""
    out: dict[str, Any] = {}
    if camera:
        ms = _number((await _ask(client, "get_bottom_camera_exposure")).get("exposure_ms"))
        if ms is not None:
            out["exposure_ms"] = ms
    if led:
        pct = _number((await _ask(client, "get_led_status")).get("intensity_pct"))
        if pct is not None:
            out["led_intensity_pct"] = pct
    if lasers:
        got = await asyncio.gather(*(_ask(client, "get_laser_power", wl) for wl in LASER_LINES))
        powers = {wl: _number(g.get("pct")) for wl, g in zip(LASER_LINES, got, strict=True)}
        powers = {wl: pct for wl, pct in powers.items() if pct is not None}
        if powers:
            out["laser_power_pct"] = powers
    return out


def _bf(meta: dict, sidecar: dict) -> dict[str, Any]:
    read = meta.get("as_read") or {}
    light = meta.get("light")
    return {
        "exposure_ms": meta.get("exposure_ms") or read.get("exposure_ms"),
        "light": light,
        # Only an LED has a brightness to state.
        "led_intensity_pct": (meta.get("led_intensity_pct") or read.get("led_intensity_pct"))
        if light == "led"
        else True,
        "captured_at": meta.get("captured_at") or sidecar.get("captured_at"),
    }


def _volume(meta: dict, sidecar: dict) -> dict[str, Any]:
    read = (meta.get("as_read") or {}).get("laser_power_pct") or {}
    out: dict[str, Any] = {
        "num_slices": meta.get("num_slices"),
        "exposure_ms": meta.get("exposure_ms"),
        "voxel_size_um": sidecar.get("voxel_size_um"),
        "acquired_at": sidecar.get("acquired_at"),
    }
    for wl in LASER_LINES:
        asked = meta.get(f"laser_power_{wl}_pct")
        # YAML gives the line back as an int key; a dict in memory may hold either.
        out[f"laser_power_{wl}_pct"] = (
            asked if asked is not None else read.get(wl, read.get(str(wl)))
        )
    return out


# What each kind of image has to say: asked for, or read back.
REQUIRED = {"bf": _bf, "volume": _volume}


def missing(kind: str, sidecar: dict) -> list[str]:
    """The required fields a sidecar leaves unsaid. Empty for a kind with no
    list of its own."""
    rule = REQUIRED.get(kind)
    if rule is None:
        return []
    return [k for k, v in rule(sidecar.get("metadata") or {}, sidecar).items() if v is None]


_said: set[tuple[str, str, tuple[str, ...]]] = set()


def note_missing(session_id: str, kind: str, sidecar: dict) -> list[str]:
    """Say what a sidecar being written leaves out: in the log and on the
    session's warnings, once per session for each set of fields, not once per
    image. The image is filed either way."""
    gone = missing(kind, sidecar)
    key = (session_id, kind, tuple(gone))
    if not gone or key in _said:
        return gone
    _said.add(key)
    msg = (
        f"{'Brightfield frames' if kind == 'bf' else 'Volumes'} in this session are being "
        f"filed without: {', '.join(gone)}. Neither the plan nor the device says them."
    )
    logger.warning("%s (session %s)", msg, session_id)
    try:
        from gently.core.event_bus import EventType, emit

        emit(
            EventType.WARNING_ISSUED,
            {"message": msg, "about": "image_metadata", "session_id": session_id, "missing": gone},
            source="image_metadata",
        )
    except Exception:
        logger.debug("could not announce the missing metadata", exc_info=True)
    return gone
