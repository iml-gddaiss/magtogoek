"""
---------------------------------------------------------------------------
rdi_reader_test.py -- tests for magtogoek.adcp.rdi_reader (Teledyne PD0)
---------------------------------------------------------------------------
Checks the PD0 reader against values produced by pycurrents (the reader it
replaces) for the WorkHorse test file, and exercises Sentinel V, VMDAS
navigation, corrupted ensembles, junk bytes, layout changes, multi-file
reading and trimming on synthetic PD0 files written by the tests.

Usage
-----
    $ cd tests && pytest rdi_reader_test.py
---------------------------------------------------------------------------
"""
from pathlib import Path

import numpy as np
import pytest

from magtogoek.adcp import rdi_reader as rr
from magtogoek.adcp.rdi_reader import RdiReader, PD0ConfigError, PD0FormatError

DATA = Path(__file__).parent / "data" / "raw_adcp_data"
WH_FILE = DATA / "iml6_2017_wh.000"
WH_REFERENCE = DATA / "iml6_2017_wh_pycurrents_reference.npz"


# ------------------------------------------------------------------------- #
# Synthetic PD0 writer                                                      #
# ------------------------------------------------------------------------- #
def _struct(layout, **values):
    """
    Bytes of one structure with the given field values (others zero).

    Parameters
    ----------
    layout : list of tuple
        Field layout from `rdi_reader`.
    **values
        Field values.

    Returns
    -------
    bytes
        Packed structure.
    """
    rec = np.zeros(1, dtype=np.dtype(layout))
    for k, v in values.items():
        rec[k] = v
    return rec.tobytes()


def make_ensemble(ens_num, ncells=3, nbeams=4, vel=None, sv=False, bt=False, nav=None,
                  nav_id_bug=False, ex=0b11111, syscfg=0x41CA, hour=12):
    """
    Build one checksum-valid PD0 ensemble.

    Parameters
    ----------
    ens_num : int
        Ensemble number (also sets the minute and second).
    ncells, nbeams : int
        Profile dimensions.
    vel : numpy.ndarray of int16, optional
        Velocities (mm/s), shape (ncells, nbeams). Default: ens_num-based.
    sv : bool
        Add Sentinel V vertical-beam and transformation blocks.
    bt : bool
        Add a Bottom Track block.
    nav : dict, optional
        Navigation field values; adds a VMDAS Navigation block.
    nav_id_bug : bool
        Write the Navigation block ID as 0 (VMDAS bug).
    ex : int
        Fixed Leader EX byte.
    syscfg : int
        Fixed Leader SysCfg word.
    hour : int
        Hour of the ensemble time.

    Returns
    -------
    bytes
        The ensemble, including its checksum.
    """
    model = "sv" if sv else "wh"
    if vel is None:
        vel = (np.arange(ncells * nbeams, dtype=np.int16).reshape(ncells, nbeams) + 10 * ens_num)
    blocks = [
        (0x0000, _struct(rr.FL_LAYOUTS[model], FWV=51, FWR=7, SysCfg=syscfg, NBeams=nbeams,
                         NCells=ncells, NPings=60, CellSize=200, Blank=176, Pulse=223,
                         Bin1Dist=410, EX=ex, EV=-1568, SPM=1)),
        (0x0080, _struct(rr.VL_LAYOUTS[model], EnsNum=ens_num % 65536, EnsNumMSB=ens_num // 65536,
                         Year=17, Month=6, Day=1, Hour=hour, Minute=ens_num % 60,
                         Second=(7 * ens_num) % 60, Hundredths=25, XducerDepth=123,
                         Heading=ens_num * 100, Pitch=-150, Roll=250, Temperature=567,
                         Pressure=12345)),
        (0x0100, np.asarray(vel, dtype="<i2").tobytes()),
        (0x0200, np.full(ncells * nbeams, 100, dtype="u1").tobytes()),
        (0x0300, np.full(ncells * nbeams, 80, dtype="u1").tobytes()),
        (0x0400, np.full(ncells * nbeams, 90, dtype="u1").tobytes()),
    ]
    if bt:
        blocks.append((0x0600, _struct(rr.BT_LAYOUT, Range1=1500, Range2=1510, Range3=0,
                                       Range4=1490, RangeMSB1=1, Vel1=-250, Vel2=300,
                                       Vel3=-32768, Vel4=5)))
    if sv:
        blocks.append((0x0F01, _struct(rr.VB_LEADER_LAYOUT, NCells=5)))
        blocks.append((0x0A00, np.array([1, -2, -32768, 4, 5], dtype="<i2").tobytes()))
        blocks.append((0x0B00, np.arange(5, dtype="u1").tobytes()))
        blocks.append((0x0C00, np.arange(5, 10, dtype="u1").tobytes()))
        blocks.append((0x3200, (np.arange(16, dtype="<i2") * 1000).tobytes()))
    if nav is not None:
        blocks.append((0x0000 if nav_id_bug else 0x2000, _struct(rr.NAV_LAYOUT, **nav)))
    header_len = 6 + 2 * len(blocks)
    offsets, body, pos = [], b"", header_len
    for bid, payload in blocks:
        offsets.append(pos)
        chunk = np.uint16(bid).tobytes() + payload
        body += chunk
        pos += len(chunk)
    nbytes = pos
    header = (b"\x7f\x7f" + np.uint16(nbytes).tobytes() + b"\x00" + bytes([len(blocks)])
              + np.array(offsets, dtype="<u2").tobytes())
    ens = header + body
    return ens + np.uint16(sum(ens) % 65536).tobytes()


def write(path, chunks):
    """Write byte chunks to `path` and return it as str."""
    Path(path).write_bytes(b"".join(chunks))
    return str(path)


# ------------------------------------------------------------------------- #
# Real WorkHorse file vs pycurrents                                         #
# ------------------------------------------------------------------------- #
def test_workhorse_matches_pycurrents_reference():
    ref = np.load(WH_REFERENCE)
    d = RdiReader(str(WH_FILE), sonar="wh", yearbase=int(ref["yearbase"])).read()
    idx = ref["index"]
    assert d.nprofs == int(ref["nprofs"])
    for k in ["dday", "heading", "pitch", "roll", "temperature", "XducerDepth", "ens_num", "num_pings"]:
        assert np.array_equal(np.asarray(d[k])[idx], ref[k]), k
    for k in ["vel", "bt_vel", "bt_depth"]:
        assert np.array_equal(np.ma.getdata(d[k])[idx], ref[k]), k
        assert np.array_equal(np.ma.getmaskarray(d[k])[idx], ref[k + "_mask"]), k
    for k in ["amp", "cor", "pg"]:
        assert np.array_equal(d[k][idx], ref[k]), k
    assert np.array_equal(d.dep, ref["dep"])
    for k in d.FL:
        assert np.array_equal(np.asarray(d.FL[k]), ref["FL_" + k]), k
    for k in d.sysconfig:
        assert d.sysconfig[k] == ref["sysconfig_" + k], k
    for k in d.trans:
        assert d.trans[k] == ref["trans_" + k], k
    for k in ["NPings", "NCells", "NBeams", "CellSize", "Pulse", "Blank", "Bin1Dist"]:
        assert d[k] == ref[k], k
    assert np.array_equal(d.vel1, d.vel[:, :, 0])


def test_yearbase_defaults_to_first_ensemble_year():
    d = RdiReader(str(WH_FILE), sonar="wh").read()
    assert d.yearbase == 2017


def test_trimming():
    full = RdiReader(str(WH_FILE), sonar="wh").read()
    trimmed = RdiReader(str(WH_FILE), sonar="wh").read(start_trim=10, end_trim=5)
    assert trimmed.nprofs == full.nprofs - 15
    assert np.array_equal(trimmed.dday, full.dday[10:-5])
    assert np.array_equal(trimmed.vel, full.vel[10:-5])
    assert trimmed.fixed_leaders.size == trimmed.nprofs
    with pytest.raises(ValueError):
        RdiReader(str(WH_FILE), sonar="wh").read(start_trim=full.nprofs, end_trim=1)
    with pytest.raises(ValueError):
        RdiReader(str(WH_FILE), sonar="wh").read(start_trim=-1)


# ------------------------------------------------------------------------- #
# Synthetic files                                                           #
# ------------------------------------------------------------------------- #
def test_scaling_and_masks(tmp_path):
    vel = np.array([[1000, -32768, 5, -7]] * 3, dtype=np.int16)
    f = write(tmp_path / "a.000", [make_ensemble(1, vel=vel, bt=True)])
    d = RdiReader(f, sonar="wh", yearbase=2017).read()
    assert d.vel[0, 0, 0] == 1.0 and d.vel[0, 0, 2] == 0.005
    assert d.vel.mask[0, 0, 1] and np.ma.getdata(d.vel)[0, 0, 1] == -32768
    assert d.heading[0] == 1.0 and d.pitch[0] == -1.5 and d.roll[0] == 2.5
    assert d.temperature[0] == 5.67 and d.XducerDepth[0] == pytest.approx(12.3)
    assert d.VL["Pressure"][0] == 12345
    assert np.array_equal(np.ma.getdata(d.bt_vel)[0], [-0.25, 0.3, -32768, 0.005])
    assert np.array_equal(np.ma.getmaskarray(d.bt_vel)[0], [False, False, True, False])
    assert d.bt_depth[0, 0] == pytest.approx((65536 + 1500) / 100)
    assert d.bt_depth.mask[0, 2]
    # dday: 1 June 2017 12:01:07.25 -> day of year 151 (0-based) + fraction
    assert d.dday[0] == pytest.approx(151 + (12 * 3600 + 60 + 7 + 0.25) / 86400, abs=1e-9)
    assert d.CellSize == 2.0 and d.Bin1Dist == 4.1
    assert np.allclose(d.dep, [4.1, 6.1, 8.1])
    assert d.sysconfig == {"angle": 20, "kHz": 300, "convex": True, "up": True}
    assert d.trans.coordsystem == "earth"


def test_bad_checksum_and_junk_are_skipped(tmp_path):
    ens = [make_ensemble(i) for i in range(1, 7)]
    corrupt = bytearray(ens[2])
    corrupt[40] ^= 0xFF                                   # breaks the checksum
    chunks = [b"JUNK" * 7, ens[0], ens[1], bytes(corrupt), b"\x7f\x7f\x00", ens[3],
              b"\x00" * 13, ens[4], ens[5], b"\x7f\x7f\x10\x00trailing"]
    f = write(tmp_path / "junk.000", chunks)
    d = RdiReader(f, sonar="wh", yearbase=2017).read()
    assert list(d.ens_num) == [1, 2, 4, 5, 6]


def test_no_ensembles_raises(tmp_path):
    f = write(tmp_path / "empty.000", [b"not a pd0 file" * 10])
    with pytest.raises(PD0FormatError):
        RdiReader(f, sonar="wh").read()


def test_bottom_track_absent_in_some_ensembles(tmp_path):
    f = write(tmp_path / "mixed.000", [make_ensemble(1, bt=True), make_ensemble(2),
                                         make_ensemble(3, bt=True)])
    d = RdiReader(f, sonar="wh", yearbase=2017).read()
    assert list(d.ens_num) == [1, 2, 3]
    assert d.bt_vel.mask[1].all() and not d.bt_vel.mask[0, 0]


def test_no_bottom_track_gives_fully_masked_arrays(tmp_path):
    f = write(tmp_path / "nobt.000", [make_ensemble(1), make_ensemble(2)])
    d = RdiReader(f, sonar="wh", yearbase=2017).read()
    assert d.bt_vel.shape == (2, 4) and d.bt_vel.mask.all() and d.bt_depth.mask.all()


def test_multiple_files_and_config_mismatch(tmp_path):
    f1 = write(tmp_path / "f1.000", [make_ensemble(1), make_ensemble(2)])
    f2 = write(tmp_path / "f2.000", [make_ensemble(3)])
    d = RdiReader([f1, f2], sonar="wh", yearbase=2017).read()
    assert list(d.ens_num) == [1, 2, 3] and d.vel.shape == (3, 3, 4)
    d = RdiReader(str(tmp_path / "f*.000"), sonar="wh", yearbase=2017).read(start_trim=1)
    assert list(d.ens_num) == [2, 3]
    f3 = write(tmp_path / "other.000", [make_ensemble(4, ncells=5)])
    with pytest.raises(PD0ConfigError):
        RdiReader([f1, f3], sonar="wh", yearbase=2017).read()


def test_sentinel_v_blocks(tmp_path):
    sv_syscfg = 0b0000_0011_0100_1011           # beam-angle code 3 (25 deg), freq code 3
    f = write(tmp_path / "sv.ENX", [make_ensemble(i, sv=True, syscfg=sv_syscfg) for i in (1, 2)])
    d = RdiReader(f, sonar="sv", yearbase=2017).read()
    assert d.sysconfig.angle == 25 and d.sysconfig.kHz == 500
    assert "spare5" in d.FL and "spare5" in d.VL.dtype.names
    assert np.array_equal(np.ma.getdata(d.vbvel)[0], [0.001, -0.002, -32768, 0.004, 0.005])
    assert d.vbvel.mask[0, 2]
    assert np.array_equal(d.VBCorrelation[0], np.arange(5))
    assert np.array_equal(d.VBIntensity[1], np.arange(5, 10))
    assert d.trans_matrix.shape == (2, 4, 4)
    assert np.allclose(d.trans_matrix[0].ravel(), np.arange(16) * 0.1)
    assert np.array_equal(d.trans_matrix1, d.trans_matrix[..., 0])


@pytest.mark.parametrize("nav_id_bug", [False, True])
def test_vmdas_navigation(tmp_path, nav_id_bug):
    lat, lon = 48.5, -68.25
    nav_ok = dict(Flags=0b101_0000_0011, Lat1_BAM4=int(lat / 180 * 2 ** 31),
                  Lon1_BAM4=int(lon / 180 * 2 ** 31), UTC_T1=(12 * 3600 + 60) * 10000,
                  Heading_BAM2=int(90 / 180 * 2 ** 15), PC_UTC_ms=1500)
    nav_bad = dict(nav_ok, Flags=0)
    f = write(tmp_path / "nav.ENS", [make_ensemble(1, nav=nav_ok, nav_id_bug=nav_id_bug),
                                       make_ensemble(2, nav=nav_bad, nav_id_bug=nav_id_bug)])
    d = RdiReader(f, sonar="wh", yearbase=2017).read()
    assert d.rawnav.size == 2
    assert d.nav_start_txy[0, 2] == pytest.approx(lat, abs=1e-7)
    assert d.nav_start_txy[0, 1] == pytest.approx(lon, abs=1e-7)
    assert d.nav_start_txy[0, 0] == pytest.approx(151 + (12 * 3600 + 60) / 86400)
    assert d.nav_start_txy.mask[1].all() and not d.nav_start_txy.mask[0].any()
    assert d.nav_heading[0] == pytest.approx(90) and d.nav_heading.mask[1]
    assert d.nav_PC_minus_UTC[0] == pytest.approx(1.5)
    assert np.array_equal(d.rawnav["Lat1_BAM4"] * 180.0 / 2 ** 31, [d.nav_start_txy.data[0, 2]] * 2)


def test_coordinate_transform_flags():
    assert rr.decode_coordinate_transform(0).coordsystem == "beam"
    assert rr.decode_coordinate_transform(0b01000).coordsystem == "xyz"
    t = rr.decode_coordinate_transform(0b11111)
    assert t == {"coordsystem": "earth", "tilts": True, "threebeam": True, "binmap": True}


def test_invalid_sonar():
    with pytest.raises(ValueError):
        RdiReader(str(WH_FILE), sonar="sw")
