"""Module that contains transformation function for adcp data.

The beam/xyz/earth coordinate transforms follow the Teledyne RDI "ADCP
Coordinate Transformation: Formulas and Calculations" manual and reproduce
the results of the `pycurrents.adcp.transform` functions that were used
before (to ~1e-15 m/s), without the pycurrents dependency.
"""

from typing import *
import numpy as np
import xarray as xr

import magtogoek.logger as l


class Transform:
    """
    Janus 4-beam transform between beam and instrument (xyz) coordinates.

    Same interface as `pycurrents.adcp.transform.Transform`. Velocities
    have beams (or x, y, z, e) on the last axis.
    """

    def __init__(self, angle: float = 30, geometry: str = "convex"):
        """
        Parameters
        ----------
        angle : float
            Beam angle from the vertical, in degrees.
        geometry : str
            Transducer face, 'convex' or 'concave'.
        """
        self.angle = angle
        self.geometry = geometry
        theta = angle * np.pi / 180
        a = 1 / (2 * np.sin(theta))
        b = 1 / (4 * np.cos(theta))
        d = a / np.sqrt(2)
        # Rows give x, y, z and error velocity from beams 1-4.
        xyz_mat = np.array([[a, -a, 0, 0],
                            [0, 0, -a, a],
                            [b, b, b, b],
                            [d, d, -d, -d]])
        if geometry != "convex":
            xyz_mat[:2] = -xyz_mat[:2]
        self.to_xyz_mat = xyz_mat.T
        self.to_beam_mat = np.linalg.inv(xyz_mat.T)

    @staticmethod
    def _propagate_mask(vel):
        """
        Mask all components of a sample where any component is masked.

        Parameters
        ----------
        vel : numpy.ndarray or numpy.ma.MaskedArray
            Transformed velocities, components on the last axis.

        Returns
        -------
        numpy.ndarray or numpy.ma.MaskedArray
            `vel`, with whole samples masked where any part was.
        """
        if not np.ma.is_masked(vel):
            return vel
        mask = np.ma.getmaskarray(vel)
        rowmask = mask.any(axis=-1)
        vel = np.ma.array(vel.data, mask=mask.copy(), copy=False, keep_mask=False)
        if rowmask.ndim == 0:
            vel[:] = np.ma.masked
        else:
            vel[rowmask, :] = np.ma.masked
        return vel

    def beam_to_xyz(self, bvel, ibad: int = None):
        """
        Transform beam velocities to x, y, z and error velocity.

        Parameters
        ----------
        bvel : array_like or numpy.ma.MaskedArray
            Beam velocities, 4 beams on the last axis.
        ibad : int, optional
            Zero-based index of a beam to exclude: a 3-beam solution is
            computed by replacing that beam with the value giving zero
            error velocity; the error velocity is then masked (masked
            input) or meaningless (plain input).

        Returns
        -------
        numpy.ndarray or numpy.ma.MaskedArray
            x, y, z, e velocities on the last axis.
        """
        if ibad is not None:
            bvel = bvel.copy()
            m = np.array([-1, -1, 1, 1])
            if ibad >= 2:
                m *= -1
            m[ibad] = 0
            bvel[..., ibad] = np.dot(bvel, m)
        xyze = self._propagate_mask(np.dot(bvel, self.to_xyz_mat))
        if ibad is not None and np.ma.isMA(bvel):
            xyze[..., 3] = np.ma.masked
        return xyze

    def xyz_to_beam(self, vel):
        """
        Transform x, y, z, e velocities to beam velocities.

        Parameters
        ----------
        vel : array_like or numpy.ma.MaskedArray
            x, y, z, e velocities on the last axis. Masked error
            velocities (3-beam solutions) are taken as 0.

        Returns
        -------
        numpy.ndarray or numpy.ma.MaskedArray
            Beam velocities, 4 beams on the last axis.
        """
        if np.ma.is_masked(vel[..., -1]):
            vel = vel.copy()
            vel[..., -1] = np.ma.filled(vel[..., -1], 0)
        return self._propagate_mask(np.dot(vel, self.to_beam_mat))


def rdi_xyz_enu(vel, heading, pitch, roll, orientation: str = "down", gimbal: bool = False):
    """
    Rotate instrument (x, y, z) velocities to east, north, up.

    Uses the RDI convention: with an internal tilt sensor (`gimbal` False)
    the pitch is corrected for roll, P = atan(tan(pitch) cos(roll)), and for
    an upward-looking instrument 180 degrees is added to the roll. The error
    velocity (4th component, if any) is returned unchanged.

    Parameters
    ----------
    vel : array_like or numpy.ma.MaskedArray
        Velocities with 3 or 4 components (x, y, z[, e]) on the last axis;
        1-D (one sample), 2-D (time, component) or 3-D (time, depth,
        component).
    heading, pitch, roll : float or array_like
        Attitude in degrees; scalars or 1-D series matching the first axis
        of `vel` (time).
    orientation : str
        'down' or 'up'.
    gimbal : bool
        True if the tilts come from a gimbaled sensor (no pitch correction).

    Returns
    -------
    numpy.ndarray or numpy.ma.MaskedArray
        Same shape as `vel`, with east, north, up replacing x, y, z.

    Notes
    -----
    NaN propagates as in the matrix product (a NaN in x, y or z gives NaN in
    east, north and up). With masked input, east and north are masked where
    x, y, z or any attitude is masked, up where x, y, z, pitch or roll is
    masked, and the error velocity keeps its own mask.
    """
    is_masked = any(np.ma.is_masked(v) for v in (vel, heading, pitch, roll))
    data = np.array(np.ma.getdata(vel), dtype=np.float64, copy=True)
    shape = data.shape
    if data.ndim == 0 or not 3 <= shape[-1] <= 4:
        raise ValueError(f"vel must have 3 or 4 components on its last axis; shape is {shape}")
    if data.ndim == 1:
        data = data.reshape(1, 1, -1)
    elif data.ndim == 2:
        data = data.reshape(shape[0], 1, shape[1])
    nt = data.shape[0]

    def attitude(value, name):
        arr = np.ma.atleast_1d(np.ma.asarray(value, dtype=np.float64))
        if arr.ndim > 1 or arr.size not in (1, nt):
            raise ValueError(f"{name} must be a scalar or a 1-D series of length {nt}.")
        return np.broadcast_to(np.ma.getdata(arr), (nt,)), np.broadcast_to(np.ma.getmaskarray(arr), (nt,))

    (h, hm), (p, pm), (r, rm) = (attitude(heading, "heading"), attitude(pitch, "pitch"),
                                 attitude(roll, "roll"))
    H, P, R = np.deg2rad(h), np.deg2rad(p), np.deg2rad(r)
    if not gimbal:
        P = np.arctan(np.tan(P) * np.cos(R))
    if orientation == "up":
        R = R + np.pi
    CH, SH, CP, SP, CR, SR = np.cos(H), np.sin(H), np.cos(P), np.sin(P), np.cos(R), np.sin(R)
    rot = np.array([[CH * CR + SH * SP * SR, SH * CP, CH * SR - SH * SP * CR],
                    [-SH * CR + CH * SP * SR, CH * CP, -SH * SR - CH * SP * CR],
                    [-CP * SR, SP, CP * CR]])  # (3, 3, time)
    out = data.copy()
    out[..., :3] = np.einsum("ijt,tcj->tci", rot, data[..., :3])

    if is_masked:
        vmask = np.ma.getmaskarray(vel).reshape(data.shape)
        xyz_bad = vmask[..., :3].any(axis=-1)
        horiz_bad = xyz_bad | (hm | pm | rm)[:, None]
        up_bad = xyz_bad | (pm | rm)[:, None]
        mask = np.zeros(data.shape, dtype=bool)
        mask[..., 0] = mask[..., 1] = horiz_bad
        mask[..., 2] = up_bad
        if data.shape[-1] == 4:
            mask[..., 3] = vmask[..., 3]
        out = np.ma.array(out, mask=mask)
    return out.reshape(shape)



def coordsystem2earth(dataset: xr.Dataset) -> xr.Dataset:
    """Transforms beam or xyz coordinates to enu coordinates

    Replace velocities variables in the dataset.

    #FIXME NEEDS SOME MORE TESTING

    Parameters
    ----------
    dataset :
        Required Variables:
            Velocities: ('v1','v2','v3','v4') or ('u', 'v', 'w', 'e').
            'heading'
            'pitch'
            'roll'
        Required Attributes:
            'beam_angle': int
            'beam_pattern': 'convex' or 'concave'
            'orientation': 'up' or 'down'
    Returns
    -------
    dataset with either:
        beam velocities ('v1','v2','v3','v4') replaced by xyz velocities ('u', 'v', 'w', 'e')
        or
        xyz velocities ('u', 'v', 'w', 'e') replaced by enu velocities ('u', 'v', 'w', 'e').

    Notes
    -----
    UHDAS transform functions are used to transform for beam coordinates and xyz to east-north-up (enu).
    These function can use a three-beam solution by faking a fourth beam.

    beam coordinates : Velocity measured along beam axis.
    xyz coordinates : Velocity in a cartesian coordinate system in the ADCP frame of reference.
    enu coordinates : East North Up measured using the heading, pitch, roll of the ADCP.
    """

    if dataset.attrs['coord_system'] == "beam" and dataset.attrs['beam_angle'] is not None:
        dataset = beam2xyze(dataset)
        dataset = percent_good_beam2xyz(dataset=dataset)

    if dataset.attrs['coord_system'] == 'xyz':
        if 'heading' in dataset and 'roll' in dataset and 'pitch' in dataset:
            if any([
                (dataset['heading'].values == 0).all(),
                (dataset['roll'].values == 0).all(),
                (dataset['pitch'].values == 0).all()
            ]):
                l.warning(
                    "One or more of Pitch, Roll and Heading values are all 0.")
            xyz2enu(dataset)
        else:
            l.warning(
                "One or more of Pitch, Roll and Heading data are missing.")

    return dataset


def beam2xyze(dataset: xr.Dataset) -> xr.Dataset:
    """Transform xyze velocities from beam velocities.

    Parameters
    ----------
    dataset :
        Required Variables
            Beam Velocities: ('v1', 'v2', 'v3','v4')
        Required Coordinates
            ["depth", "time"]
        Required Attributes:
            `beam_angle`: int
            `beam_pattern`: `convex` or `concave`
    Returns
    -------
    dataset with beam velocities ('v1','v2','v3','v4') replaced by xyz ('u', 'v', 'w', 'e').
    """
    trans = Transform(angle=dataset.attrs['beam_angle'], geometry=dataset.attrs['beam_pattern'])

    beam_velocities = ('v1', 'v2', 'v3', 'v4')
    xyze_velocities = ('u', 'v', 'w', 'e')

    trans_vel = trans.beam_to_xyz(np.stack([dataset[v].T for v in beam_velocities], axis=2))
    for i, v in enumerate(xyze_velocities):
        dataset[v] = (["depth", "time"], np.round(trans_vel[:, :, i].T, decimals=3))
    l.log('Water velocities transformed from beam to xyz coordinates.')
    dataset = dataset.drop_vars(beam_velocities)

    bt_beam_velocities = ('bt_v1', 'bt_v2', 'bt_v3', 'bt_v4')
    bt_xyze_velocities = ('bt_u', 'bt_v', 'bt_w', 'bt_e')

    if all(v in dataset for v in bt_beam_velocities):
        trans_vel = trans.beam_to_xyz(np.stack([dataset[v].T for v in bt_beam_velocities], axis=1))
        for i, v in enumerate(bt_xyze_velocities):
            dataset[v] = (["time"], np.round(trans_vel[:, i].T, decimals=3))
        l.log('Bottom velocities transformed from beam to xyz coordinates.')
        dataset = dataset.drop_vars(bt_beam_velocities)

    dataset.attrs['coord_system'] = "xyz"

    return dataset


def percent_good_beam2xyz(dataset: xr.Dataset) -> xr.Dataset:
    """Compute the Percent Good as the average of each beam Percent Good"""
    _beam_pg_good = [f'pg{i + 1}' for i in range(4)]
    _pg_good = np.mean([dataset[v].values for v in _beam_pg_good], axis=0)
    dataset['pg'] = (["depth", "time"], np.round(_pg_good, decimals=0))
    l.warning("Percent Good was computed as the averaged of the Beams Percent Good.")
    dataset = dataset.drop_vars(_beam_pg_good)
    return dataset


def xyz2beam(dataset: xr.Dataset) -> xr.Dataset:
    """Transform beam velocities from xyz velocities.

    Parameters
    ----------
    dataset :
        Required Variables
            Beam Velocities: ('u', 'v', 'w', 'e')
        Required Coordinates
            ["depth", "time"]
        Required Attributes:
            `beam_angle`: int
            `beam_pattern`: `convex` or `concave`
    Returns
    -------
    dataset with xyz ('u', 'v', 'w', 'e') replaced by beam velocities ('v1','v2','v3','v4').
    """
    trans = Transform(angle=dataset.attrs['beam_angle'], geometry=dataset.attrs['beam_pattern'])

    xyze_velocities = ('u', 'v', 'w', 'e')
    beam_velocities = ('v1', 'v2', 'v3', 'v4')

    trans_vel = trans.xyz_to_beam(np.stack([dataset[v].T for v in xyze_velocities], axis=2))
    for i, v in enumerate(beam_velocities):
        dataset[v] = (["depth", "time"], np.round(trans_vel[:, :, i].T, decimals=3))

    l.log('Water velocities transformed from xyz to beam coordinates.')
    dataset = dataset.drop_vars(xyze_velocities)

    bt_xyze_velocities = ('bt_u', 'bt_v', 'bt_w', 'bt_e')
    bt_beam_velocities = ('bt_v1', 'bt_v2', 'bt_v3', 'bt_v4')

    if all(v in dataset for v in bt_xyze_velocities):
        trans_vel = trans.xyz_to_beam(np.stack([dataset[v].T for v in bt_xyze_velocities], axis=1))
        for i, v in enumerate(bt_beam_velocities):
            dataset[v] = (["time"], np.round(trans_vel[:, i].T, decimals=3))

        l.log('Bottom velocities transformed from xyz to beam coordinates.')
        dataset = dataset.drop_vars(bt_xyze_velocities)

    dataset.attrs['coord_system'] = "beam"

    return dataset


def xyz2enu(dataset: xr.Dataset):
    """Transform velocities from xyz velocities to enu.

    Parameters
    ----------
    dataset :
        Required Variables:
            'u', 'v', 'w', 'e'
            'heading'
            'pitch'
            'roll'
        Required Attributes:
            `orientation`: 'up' or 'down
    """
    velocities = ('u', 'v', 'w', 'e')
    bt_velocities = ('bt_u', 'bt_v', 'bt_w', 'bt_e')

    enu = rdi_xyz_enu(
        np.stack([dataset[v].T for v in velocities], axis=2),
        dataset['heading'], dataset['pitch'], dataset['roll'],
        orientation=dataset.attrs['orientation'],
    )
    for i, v in enumerate(velocities):
        dataset[v].values = np.round(enu[:, :, i].T, decimals=3)

    l.log('Water velocities transformed from xyze to earth coordinates.')
    if all(v in dataset for v in bt_velocities):
        bt_enu = rdi_xyz_enu(
            np.stack([dataset[v].T for v in bt_velocities], axis=1),
            dataset['heading'], dataset['pitch'], dataset['roll'],
            orientation=dataset.attrs['orientation'],
        )
        for i, v in enumerate(bt_velocities):
            dataset[v].values = np.round(bt_enu[:, i].T, decimals=3)
        l.log('Bottom velocities transformed from xyze to earth coordinates.')

    dataset.attrs['coord_system'] = "earth"

