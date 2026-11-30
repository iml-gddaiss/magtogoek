"""
---------------------------------------------------------------------------
adcp_plots_test.py -- smoke tests for the ADCP figures
---------------------------------------------------------------------------
Draws ADCP figures from a small synthetic dataset so that library changes
breaking the plotting code (e.g. numpy functions fed xarray scalars) are
caught by the test suite, which otherwise never makes figures.

Usage
-----
    $ pytest tests/adcp_plots_test.py
---------------------------------------------------------------------------
"""
import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import xarray as xr

from magtogoek.adcp.plots import plot_velocity_polar_hist


def _synthetic_dataset(n_depth=12, n_time=200):
    """
    Build a minimal ADCP-like dataset with flagged u and v.

    Parameters
    ----------
    n_depth : int
        Number of depth bins.
    n_time : int
        Number of ensembles.

    Returns
    -------
    xarray.Dataset
        Dataset with `u`, `v`, their `_QC` flags and a `depth` coordinate.
    """
    rng = np.random.default_rng(0)
    depth = np.linspace(2.0, 24.0, n_depth)
    time = np.datetime64("2024-01-01") + np.arange(n_time) * np.timedelta64(15, "m")
    shape = (n_depth, n_time)
    ds = xr.Dataset(coords={"depth": depth, "time": time})
    for name in ("u", "v"):
        ds[name] = (("depth", "time"), rng.normal(0, 0.3, shape), {"ancillary_variables": f"{name}_QC"})
        flags = np.ones(shape, dtype=np.int8)
        flags[:, :10] = 4
        ds[f"{name}_QC"] = (("depth", "time"), flags)
    return ds


def test_plot_velocity_polar_hist():
    """The polar histogram is drawn with one axis per depth range."""
    fig = plot_velocity_polar_hist(_synthetic_dataset(), nrows=2, ncols=3, uv=("u", "v"), flag_thres=2)
    assert fig is not None
    assert len(fig.axes) >= 6
    plt.close(fig)
