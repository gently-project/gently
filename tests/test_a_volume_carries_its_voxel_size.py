"""A stack says how big its voxels are, in its sidecar and in the TIFF itself.

"is the pixel size metadata not stored with the HF volumes? Is it (1.0,
0.1625, 0.1625) for all?" It was stored nowhere: the published TIFFs had
resolution 1/1 and a description of their shape, and the sidecars that held
the scan settings had not gone with them. And Z was never 1 µm: each embryo's
calibration sets its own scan range, cut into the same number of slices.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import tifffile
import yaml

from gently.core.coordinates import SPIM_PIXEL_SIZE_UM, SPIM_SHEET_UM_PER_DEG, spim_voxel_size_um
from gently.core.file_store import FileStore

CAL = {"galvo_amplitude": 0.4, "piezo_amplitude": 39.9, "B": {"galvo_amplitude": 0.5}}
STACK = np.arange(1 * 50 * 8 * 16, dtype=np.uint16).reshape(1, 50, 8, 16)


def test_z_is_the_galvo_range_over_the_gaps_between_slices():
    z, y, x = spim_voxel_size_um((50, 512, 2048), CAL)
    assert z == pytest.approx(0.4 * SPIM_SHEET_UM_PER_DEG / 49, abs=1e-4)
    assert y == x == SPIM_PIXEL_SIZE_UM == 0.1625
    # side B scans with its own range
    assert spim_voxel_size_um((50, 512, 2048), CAL, "B")[0] == pytest.approx(
        0.5 * SPIM_SHEET_UM_PER_DEG / 49, abs=1e-4
    )


def test_z_is_not_guessed():
    assert spim_voxel_size_um((50, 512, 2048), None)[0] is None  # range not recorded
    assert spim_voxel_size_um((512, 2048), CAL)[0] is None  # one plane
    assert spim_voxel_size_um((1, 512, 2048), CAL)[0] is None


def _read(path: Path) -> tuple[list, tuple, int, int, np.ndarray]:
    with tifffile.TiffFile(path) as tf:
        tags = tf.pages.first.tags
        num, den = tags["XResolution"].value
        return (
            tf.shaped_metadata[0]["voxel_size_um"],
            tf.series[0].shape,
            round(num / den),
            tags["ResolutionUnit"].value,
            tf.asarray(),
        )


@pytest.mark.parametrize("moved", [False, True], ids=["written", "moved in"])
def test_a_stored_volume_carries_it_in_the_sidecar_and_in_the_tiff(tmp_path, moved):
    store = FileStore(tmp_path / "store")
    sid = store.create_session("s")
    meta = {"num_slices": 50, "calibration": CAL}
    if moved:  # as the device layer leaves it: a bare tifffile write
        incoming = tmp_path / "incoming.tif"
        tifffile.imwrite(incoming, STACK)
        path = store.register_volume(sid, "embryo_1", 0, incoming, metadata=meta)
    else:
        path = store.put_volume(sid, "embryo_1", 0, STACK, metadata=meta)

    want = spim_voxel_size_um(STACK.shape, CAL)
    assert store.get_volume_meta(sid, "embryo_1", 0)["voxel_size_um"] == want
    in_file, shape, per_cm, unit, pixels = _read(path)
    assert in_file == want
    assert per_cm == round(1e4 / 0.1625) and unit == 3  # pixels per centimetre
    assert shape == STACK.shape and np.array_equal(pixels, STACK)  # still the same stack


def test_side_b_is_scaled_by_side_bs_scan(tmp_path):
    store = FileStore(tmp_path / "store")
    sid = store.create_session("s")
    store.put_volume(sid, "embryo_1", 0, STACK, metadata={"calibration": CAL}, side="B")
    sidecar = yaml.safe_load(
        next((tmp_path / "store").rglob("volumes/B/*.meta.yaml")).read_text(encoding="utf-8")
    )
    assert sidecar["voxel_size_um"] == spim_voxel_size_um(STACK.shape, CAL, "B")
