"""An image's sidecar says what the devices were set to, and the store
complains when it does not.

A plan that leaves the exposure unset runs at the camera's own; the sidecar
wrote what the plan asked, so a month of brightfield frames recorded no
exposure and most volumes no laser power. Now the devices are asked as the
image is taken, and a sidecar that still lacks a required field is said.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import numpy as np

from gently.core import image_metadata
from gently.core.file_store import FileStore
from gently.core.image_metadata import missing, read_back


def _devices():
    c = MagicMock()
    c.get_bottom_camera_exposure = AsyncMock(return_value={"success": True, "exposure_ms": 11.2})
    c.get_led_status = AsyncMock(return_value={"success": True, "intensity_pct": 1})
    c.get_laser_power = AsyncMock(
        side_effect=lambda wl: {"success": True, "wavelength": wl, "pct": wl / 100}
    )
    return c


def test_the_devices_are_asked_and_a_read_that_fails_is_left_out():
    c = _devices()
    c.get_led_status = AsyncMock(side_effect=RuntimeError("no LED"))
    got = asyncio.run(read_back(c, camera=True, led=True, lasers=True))
    assert got == {
        "exposure_ms": 11.2,
        "laser_power_pct": {405: 4.05, 488: 4.88, 561: 5.61, 637: 6.37},
    }
    # A client with none of the reads (a bare mock) gives nothing, and no error.
    assert asyncio.run(read_back(MagicMock(), camera=True, led=True, lasers=True)) == {}


def test_what_a_sidecar_leaves_unsaid_is_named():
    old_frame = {
        "metadata": {
            "light": "led",
            "led_intensity_pct": 1,
            "exposure_ms": None,
            "captured_at": "2026-10-07T18:39:16",
        }
    }
    assert missing("bf", old_frame) == ["exposure_ms"]
    room = {
        "metadata": {
            "light": "room",
            "exposure_ms": 8.0,
            "captured_at": "t",
        }
    }
    assert missing("bf", room) == []  # a room light has no brightness to state
    volume = {
        "voxel_size_um": [1.0, 0.1625, 0.1625],
        "acquired_at": "t",
        "metadata": {
            "num_slices": 50,
            "exposure_ms": 10.0,
            "laser_power_488_pct": 3.0,
            "as_read": {"laser_power_pct": {"405": 0.0, 561: 5.0}},
        },
    }
    assert missing("volume", volume) == ["laser_power_637_pct"]
    assert missing("operate_marked", {}) == []  # no list of its own yet


def test_the_store_says_it_once_a_session_and_files_the_image_anyway(tmp_path, caplog):
    image_metadata._said.clear()
    store = FileStore(tmp_path)
    sid = "s1"
    store.create_session(sid, name="t")
    frame = np.zeros((4, 4), dtype=np.uint16)
    with caplog.at_level(logging.WARNING, logger="gently.core.image_metadata"):
        for _ in range(3):
            path = store.put_snapshot(sid, "bf", frame, metadata={"light": "led"})
            assert path.exists()
    said = [r for r in caplog.records if "filed without" in r.getMessage()]
    assert len(said) == 1 and "exposure_ms" in said[0].getMessage()
