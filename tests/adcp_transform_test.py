"""
---------------------------------------------------------------------------
adcp_transform_test.py -- tests for magtogoek.adcp.transform
---------------------------------------------------------------------------
Checks the beam/xyz/earth coordinate transforms against values produced by
pycurrents (the implementation they replace) and against basic properties
(round trips, pure heading rotation, masking).

Usage
-----
    $ cd tests && pytest adcp_transform_test.py
---------------------------------------------------------------------------
"""
from pathlib import Path

import numpy as np
import pytest

from magtogoek.adcp.transform import Transform, rdi_xyz_enu

REFERENCE = Path(__file__).parent / "data" / "raw_adcp_data" / "adcp_transform_pycurrents_reference.npz"


@pytest.fixture(scope="module")
def ref():
    return np.load(REFERENCE)


@pytest.mark.parametrize("angle", [20, 25, 30])
@pytest.mark.parametrize("geometry", ["convex", "concave"])
def test_beam_xyz_matches_pycurrents(ref, angle, geometry):
    tr = Transform(angle=angle, geometry=geometry)
    np.testing.assert_allclose(tr.beam_to_xyz(ref["vel"]), ref[f"beam_to_xyz_{angle}_{geometry}"],
                               rtol=0, atol=1e-12)
    np.testing.assert_allclose(tr.xyz_to_beam(ref["vel"]), ref[f"xyz_to_beam_{angle}_{geometry}"],
                               rtol=0, atol=1e-12)


@pytest.mark.parametrize("orientation", ["up", "down"])
@pytest.mark.parametrize("gimbal", [False, True])
def test_xyz_enu_matches_pycurrents(ref, orientation, gimbal):
    enu = rdi_xyz_enu(ref["vel"], ref["heading"], ref["pitch"], ref["roll"],
                      orientation=orientation, gimbal=gimbal)
    np.testing.assert_allclose(enu, ref[f"xyz_enu_{orientation}_{int(gimbal)}"], rtol=0, atol=1e-12)


def test_round_trip():
    rng = np.random.default_rng(0)
    vel = rng.normal(size=(10, 5, 4))
    tr = Transform(angle=20, geometry="convex")
    np.testing.assert_allclose(tr.xyz_to_beam(tr.beam_to_xyz(vel)), vel, atol=1e-12)


def test_heading_only_rotation():
    vel = np.array([[1.0, 0.0, 0.5, 0.1]])
    enu = rdi_xyz_enu(vel, heading=[90.0], pitch=[0.0], roll=[0.0], orientation="down")
    # x (starboard) pointing east when the instrument heads east -> points south
    np.testing.assert_allclose(enu[0], [0.0, -1.0, 0.5, 0.1], atol=1e-15)


def test_masked_beam_masks_whole_sample():
    vel = np.ma.array(np.ones((2, 4)), mask=[[True, False, False, False], [False] * 4])
    xyze = Transform(angle=20).beam_to_xyz(vel)
    assert xyze.mask[0].all() and not xyze.mask[1].any()


def test_three_beam_solution_masks_error_velocity():
    vel = np.ma.array(np.array([[0.1, 0.2, 0.3, 0.4]]))
    xyze = Transform(angle=20).beam_to_xyz(vel, ibad=1)
    assert xyze.mask[0, 3] and not xyze.mask[0, :3].any()


def test_masked_attitude():
    vel = np.ones((2, 1, 4))
    heading = np.ma.array([10.0, 20.0], mask=[False, True])
    enu = rdi_xyz_enu(vel, heading, [1.0, 1.0], [2.0, 2.0])
    assert not enu.mask[0].any()
    assert enu.mask[1, 0, :2].all() and not enu.mask[1, 0, 2:].any()
