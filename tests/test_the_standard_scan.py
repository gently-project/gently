"""An embryo is imaged with the standard scan: 49 µm, 1 µm between 50 slices.

"do you think we should adapt the gently imaging protocol to replicate how
micromanager does the scanning?" Every diSPIM-plugin acquisition on the rig
is 50 slices 1 µm apart. Calibration here set each embryo's range from its own
extent instead, so each embryo had a Z step of its own (0.67 to 1.08 µm) and
nothing downstream knew.
"""

from __future__ import annotations

import pytest

from gently.calibration import atoms
from gently.core.coordinates import (
    SPIM_SHEET_UM_PER_DEG,
    SPIM_STANDARD_SCAN_UM,
    scan_geometry,
    spim_voxel_size_um,
)

STANDARD_DEG = SPIM_STANDARD_SCAN_UM / SPIM_SHEET_UM_PER_DEG


@pytest.mark.parametrize("extent_deg", [0.2, 0.3, 0.4])
def test_an_embryo_of_any_size_gets_the_same_scan_and_a_one_micron_step(extent_deg):
    geo = scan_geometry(-extent_deg / 2, extent_deg / 2, 100.0, 3.0, z_buffer_um=25.0)
    assert geo["galvo_amplitude"] == pytest.approx(STANDARD_DEG)
    assert spim_voxel_size_um((50, 512, 2048), geo)[0] == pytest.approx(1.0, abs=1e-3)


def test_the_scan_is_centred_on_the_embryo_and_the_piezo_follows_the_fit():
    geo = scan_geometry(-0.05, 0.25, 96.0, 3.0, z_buffer_um=25.0)
    assert geo["galvo_center"] == pytest.approx(0.1)
    assert geo["piezo_center"] == pytest.approx(96.0 * 0.1 + 3.0)
    assert geo["piezo_amplitude"] == pytest.approx(STANDARD_DEG * 96.0)


@pytest.mark.parametrize("slope", [43.3, 122.0])  # fits that were made, and imaged with
def test_a_fit_that_is_not_believed_does_not_steer_the_piezo(slope):
    geo = scan_geometry(-0.15, 0.15, slope, 0.0, z_buffer_um=25.0)
    assert geo["piezo_amplitude"] == pytest.approx(SPIM_STANDARD_SCAN_UM)


def test_a_sample_or_a_buffer_that_needs_more_still_gets_it():
    big = scan_geometry(-0.3, 0.3, 100.0, 0.0, z_buffer_um=25.0)  # 60 µm across
    assert big["galvo_amplitude"] == pytest.approx(0.3 + 0.25)
    asked = scan_geometry(-0.15, 0.15, 100.0, 0.0, z_buffer_um=50.0)
    assert asked["galvo_amplitude"] == pytest.approx(0.15 + 0.5)


def test_both_calibration_paths_use_it():
    args = (-0.15, 0.15, 98.0, 1.0, 25.0)
    assert atoms.geometry(*args) == scan_geometry(*args)
