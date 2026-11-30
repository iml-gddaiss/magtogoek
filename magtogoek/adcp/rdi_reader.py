"""
---------------------------------------------------------------------------
rdi_reader.py -- vectorized reader for Teledyne RDI PD0 binary ADCP files
---------------------------------------------------------------------------
Reads Teledyne RDI PD0 files (WorkHorse `.000`/`.PD0`, Sentinel V and VMDAS
`.ENR`/`.ENS`/`.ENX`/`.STA`/`.LTA`, Ocean Surveyor) into a `Bunch` whose
field names and units follow `pycurrents.adcp.rdiraw.Multiread.read()`,
so that `magtogoek.adcp.loader` can use either reader. It replaces the
pycurrents dependency with numpy alone (no compiled code).

How it works: each file is loaded as one byte array; every ensemble
(`0x7F7F` header) is located and checksum-validated in a single vectorized
pass; ensembles are grouped by data-type layout; and each data block is
decoded for all ensembles of a group at once through numpy structured
dtypes. There is no per-ensemble Python loop.

Differences from pycurrents, by design:
- Ensembles failing their checksum are dropped (and counted in the log).
  pycurrents reads WorkHorse files at a fixed stride without checking
  checksums, so corrupted ensembles (e.g. with timestamps years off)
  reach the output.
- Bytes that do not belong to a valid ensemble are skipped wherever they
  are in the file, not only at its end.
- Structure fields lying past the end of their block (short Bottom Track
  or Navigation blocks from old firmware) are zero instead of being read
  from the following block.
- Files whose configuration (cells, cell size, blank, beams) differs raise
  an error instead of silently returning only the first group of files.
- The `xyze`/`bt_xyze` fields that pycurrents adds for beam-coordinate
  data are not produced (magtogoek does its own transforms).

Written from the RDI PD0 output format specifications ("WorkHorse Commands
and Output Data Format", "Sentinel V Operation Manual", "VmDas User's
Guide"); dtype layouts and field names match pycurrents for compatibility.

Usage
-----
    $ python -m magtogoek.adcp.rdi_reader FILE.000 [FILE2.000 ...]
    $ python -m magtogoek.adcp.rdi_reader --sonar sv --yearbase 2024 '*.ENX'

    >>> from magtogoek.adcp.rdi_reader import RdiReader
    >>> data = RdiReader("iml6_2017_wh.000", sonar="wh").read()
    >>> data.vel.shape   # (time, depth, beam), m/s, masked where bad
---------------------------------------------------------------------------
"""
import argparse
import time as _time
import typing as tp
from pathlib import Path

import numpy as np

import magtogoek.logger as l
from magtogoek.utils import get_files_from_expression

RDI_SONARS = ("wh", "sv", "os", "bb")
BAD_VELOCITY = -32768

# ------------------------------------------------------------------------- #
# PD0 data-type identifiers                                                 #
# ------------------------------------------------------------------------- #
ID_FIXED_LEADER = 0x0000
ID_VARIABLE_LEADER = 0x0080
ID_VELOCITY = 0x0100
ID_CORRELATION = 0x0200
ID_INTENSITY = 0x0300
ID_PERCENT_GOOD = 0x0400
ID_STATUS = 0x0500
ID_BOTTOM_TRACK = 0x0600
ID_NAVIGATION = 0x2000          # VMDAS
ID_TRANSFORMATION = 0x3200      # Sentinel V
ID_VB_LEADER = 0x0F01           # Sentinel V vertical (fifth) beam
ID_VB_VELOCITY = 0x0A00
ID_VB_CORRELATION = 0x0B00
ID_VB_INTENSITY = 0x0C00
ID_VB_PERCENT_GOOD = 0x0D00

# Profile arrays (ncells x nbeams per ensemble): id -> (output name, dtype).
PROFILE_BLOCKS = {
    ID_VELOCITY: ("vel", "<i2"),
    ID_CORRELATION: ("cor", "u1"),
    ID_INTENSITY: ("amp", "u1"),
    ID_PERCENT_GOOD: ("pg", "u1"),
}
# Vertical-beam arrays (vb_ncells per ensemble).
VB_BLOCKS = {
    ID_VB_VELOCITY: ("vbvel", "<i2"),
    ID_VB_CORRELATION: ("VBCorrelation", "u1"),
    ID_VB_INTENSITY: ("VBIntensity", "u1"),
    ID_VB_PERCENT_GOOD: ("VBPercentGood", "u1"),
}

# ------------------------------------------------------------------------- #
# Structure layouts (fields after the 2-byte block ID)                      #
# ------------------------------------------------------------------------- #
_FL_BB = [
    ("FWV", "u1"), ("FWR", "u1"), ("SysCfg", "<u2"), ("spare1", "u1"),
    ("spare2", "u1"), ("NBeams", "u1"), ("NCells", "u1"), ("NPings", "<u2"),
    ("CellSize", "<u2"), ("Blank", "<u2"), ("SPM", "u1"),
    ("LowCorrThresh", "u1"), ("NCodeReps", "u1"), ("PGMin", "u1"),
    ("EVMax", "<u2"), ("TPP_min", "u1"), ("TPP_sec", "u1"), ("TPP_hun", "u1"),
    ("EX", "u1"), ("EA", "<i2"), ("EV", "<i2"), ("EZ", "u1"), ("SA", "u1"),
    ("Bin1Dist", "<u2"), ("Pulse", "<u2"), ("RL0", "u1"), ("RL1", "u1"),
    ("WA", "u1"), ("spare3", "u1"), ("TransLag", "<u2"),
]
_FL_WH = (_FL_BB[:3] + [("RealSimFlag", "u1"), ("LagLength", "u1")] + _FL_BB[5:]
          + [("CPU_SN", "S8"), ("WB", "<u2"), ("CQ", "u1"), ("spare4", "u1"),
             ("Inst_SN", "S4"), ("BeamAngle", "u1")])
_FL_SV = _FL_WH + [("spare5", "u1")]
FL_LAYOUTS = {"bb": _FL_BB, "wh": _FL_WH, "sv": _FL_SV, "os": _FL_BB}

_VL_BASE = [
    ("EnsNum", "<u2"), ("Year", "u1"), ("Month", "u1"), ("Day", "u1"),
    ("Hour", "u1"), ("Minute", "u1"), ("Second", "u1"), ("Hundredths", "u1"),
    ("EnsNumMSB", "u1"), ("BIT", "<u2"), ("SoundSpeed", "<u2"),
    ("XducerDepth", "<u2"), ("Heading", "<u2"), ("Pitch", "<i2"),
    ("Roll", "<i2"), ("Salinity", "<u2"), ("Temperature", "<i2"),
    ("MPT_minutes", "u1"), ("MPT_seconds", "u1"), ("MPT_hundredths", "u1"),
    ("HeadingStd", "u1"), ("PitchStd", "u1"), ("RollStd", "u1"),
]
_VL_BB = _VL_BASE + [(f"ADC{i}", "u1") for i in range(8)]
_VL_WH = _VL_BB + [
    ("ESW", "<u4"), ("spare1", "<u2"), ("Pressure", "<i4"),
    ("PressureStd", "<u4"), ("spare2", "u1"), ("RTCCentury", "u1"),
    ("RTCYear", "u1"), ("RTCMonth", "u1"), ("RTCDay", "u1"), ("RTCHour", "u1"),
    ("RTCMinute", "u1"), ("RTCSecond", "u1"), ("RTCHundredths", "u1"),
]
_VL_SV = _VL_WH + [("spare5", "u1")]
_VL_OS = _VL_BASE + [("reserved1", "S8"), ("ESW1", "u1"), ("ESW2", "u1"),
                     ("ESW3", "u1"), ("ESW4", "u1")]
VL_LAYOUTS = {"bb": _VL_BB, "wh": _VL_WH, "sv": _VL_SV, "os": _VL_OS}

BT_LAYOUT = (
    [("NPings", "<u2"), ("pad1", "<u2"), ("BC", "u1"), ("BA", "u1"),
     ("pad2", "u1"), ("BM", "u1"), ("BE", "<u2"), ("pad3", "<u4")]
    + [(f"Range{i}", "<u2") for i in range(1, 5)]
    + [(f"Vel{i}", "<i2") for i in range(1, 5)]
    + [(f"Cor{i}", "u1") for i in range(1, 5)]
    + [(f"EvalAmp{i}", "u1") for i in range(1, 5)]
    + [("pad4", "S30"), ("BX", "<u2")]
    + [(f"RSSIAmp{i}", "u1") for i in range(1, 5)]
    + [("Gain", "u1")]
    + [(f"RangeMSB{i}", "u1") for i in range(1, 5)]
)

NAV_LAYOUT = [
    ("UTCDay", "u1"), ("UTCMonth", "u1"), ("UTCYear", "<u2"),
    ("UTC_T1", "<u4"), ("PC_UTC_ms", "<i4"), ("Lat1_BAM4", "<i4"),
    ("Lon1_BAM4", "<i4"), ("UTC_T2", "<u4"), ("Lat2_BAM4", "<i4"),
    ("Lon2_BAM4", "<i4"), ("AvgSpeed_mms", "<i2"), ("AvgTrackT_BAM2", "<i2"),
    ("AvgTrackM_BAM2", "<i2"), ("SMG_mms", "<i2"), ("DMG_BAM2", "<i2"),
    ("spare1", "<i2"), ("Flags", "<u2"), ("spare2", "<i2"), ("EnsNum", "<u4"),
    ("EnsYear", "<u2"), ("EnsDay", "u1"), ("EnsMonth", "u1"),
    ("EnsTime", "<u4"), ("Pitch_BAM2", "<i2"), ("Roll_BAM2", "<i2"),
    ("Heading_BAM2", "<i2"), ("NSpeed", "<u2"), ("NTrackT", "<u2"),
    ("NTrackM", "<u2"), ("NHeading", "<u2"), ("NPitchRoll", "<u2"),
]

VB_LEADER_LAYOUT = [
    ("NCells", "<u2"), ("NPings", "<u2"), ("CellSize", "<u2"),
    ("Bin1Dist", "<u2"), ("Mode", "<u2"), ("Pulse", "<u2"), ("Lag", "<u2"),
    ("NCode", "<u2"), ("RSSI_Threshold", "<u2"), ("ShallowBin", "<u2"),
    ("StartBin", "<u2"), ("ShallowRSSIBin", "<u2"),
    ("MaxCoreThreshold", "<u2"), ("MinCoreThreshold", "<u2"),
    ("PingOffsetTime", "<i2"), ("Spare1", "<u2"), ("DepthScreen", "<u2"),
    ("PercentGoodThreshold", "<u2"), ("PercentDOProofing", "<u2"),
]

TRANSFORMATION_DTYPE = np.dtype([("matrix", "<i2", (4, 4))])

# VMDAS navigation flag bits.
_NAV_UPDATED = 1
_NAV_PSN_VALID = 1 << 1
_NAV_HEADING_VALID = 1 << 8
_NAV_CLOCK_OFFSET_VALID = 1 << 10

_BEAM_ANGLES = (15, 20, 30, 25)                      # 25 => Sentinel V
_FREQUENCIES_KHZ = (75, 150, 300, 600, 1200, 2400, 38, 45)
_SV_FREQUENCIES_KHZ = (0, 0, 300, 500, 1000, 0, 0, 0)
_COORDINATE_SYSTEMS = ("beam", "xyz", "ship", "earth")


class Bunch(dict):
    """
    Dictionary whose items are also attributes.

    Same interface as the pycurrents and `rti_reader` Bunch, so either
    reader's output can be passed to `magtogoek.adcp.loader`.
    """

    def __init__(self, *args, **kwargs):
        dict.__init__(self)
        self.__dict__ = self
        for arg in args:
            self.__dict__.update(arg)
        self.__dict__.update(kwargs)

    def __str__(self):
        return ("Dictionary with access to the following as attributes:\n"
                + "\n".join(str(k) for k in self.keys()) + "\n")

    def split(self, var: str):
        """
        Add one array per beam, `<var>1`, `<var>2`, ..., from the last axis.

        Parameters
        ----------
        var : str
            Name of an array whose last axis indexes beams.
        """
        for i in range(self[var].shape[-1]):
            self[f"{var}{i + 1}"] = self[var][..., i]


class PD0FormatError(Exception):
    """Raised when a file holds no readable PD0 ensembles."""


class PD0ConfigError(Exception):
    """Raised when files to be concatenated have different configurations."""


# ------------------------------------------------------------------------- #
# Low-level helpers                                                         #
# ------------------------------------------------------------------------- #
def _trimmed_dtype(layout: list, nbytes: int) -> np.dtype:
    """
    Drop trailing fields of a layout until its dtype fits in `nbytes`.

    Firmware versions emit leaders of different lengths.

    Parameters
    ----------
    layout : list of tuple
        Field specifications accepted by `numpy.dtype`.
    nbytes : int
        Bytes available for the structure.

    Returns
    -------
    numpy.dtype
        Structured dtype with at most `nbytes` bytes.
    """
    fields = list(layout)
    dtype = np.dtype(fields)
    while dtype.itemsize > nbytes and fields:
        fields.pop()
        dtype = np.dtype(fields)
    return dtype


def _u16(buf: np.ndarray, pos: np.ndarray) -> np.ndarray:
    """
    Read little-endian unsigned 16-bit integers at byte offsets.

    Parameters
    ----------
    buf : numpy.ndarray of uint8
        File content.
    pos : numpy.ndarray of int
        Byte offsets.

    Returns
    -------
    numpy.ndarray of int64
        Decoded values.
    """
    return buf[pos].astype(np.int64) | (buf[pos + 1].astype(np.int64) << 8)


def _gather(buf: np.ndarray, pos: np.ndarray, nbytes: int, available: int) -> np.ndarray:
    """
    Copy `nbytes` bytes at each position; bytes past `available` are zero.

    Parameters
    ----------
    buf : numpy.ndarray of uint8
        File content.
    pos : numpy.ndarray of int64
        Start offset of the structure in each ensemble.
    nbytes : int
        Size of the structure to extract.
    available : int
        Bytes actually present in the block (may be less than `nbytes`).

    Returns
    -------
    numpy.ndarray of uint8
        C-contiguous array of shape (len(pos), nbytes).
    """
    take = min(nbytes, max(available, 0))
    out = np.zeros((pos.size, nbytes), dtype=np.uint8)
    if take > 0:
        out[:, :take] = buf[pos[:, None] + np.arange(take)]
    return out


def find_ensembles(buf: np.ndarray) -> tp.Tuple[np.ndarray, np.ndarray, int]:
    """
    Locate checksum-valid PD0 ensembles in a byte buffer.

    Parameters
    ----------
    buf : numpy.ndarray of uint8
        File content.

    Returns
    -------
    starts : numpy.ndarray of int64
        Byte offset of each valid, non-overlapping ensemble, in file order.
    nbytes : numpy.ndarray of int64
        Length of each ensemble, excluding its 2-byte checksum.
    n_bad_checksum : int
        Number of ensemble-like records (header found, same length as the
        valid ensembles) that failed their checksum and were dropped.
    """
    size = buf.size
    cand = np.flatnonzero((buf[:-1] == 0x7F) & (buf[1:] == 0x7F))
    cand = cand[cand + 6 <= size]
    nb = _u16(buf, cand + 2)
    fits = (nb > 6) & (cand + nb + 2 <= size)
    cand, nb = cand[fits], nb[fits]

    # Sum of bytes [c, c + nb) for every candidate via a cumulative sum. The
    # uint32 sum wraps modulo 2**32, which leaves the low 16 bits exact.
    csum = np.zeros(size + 1, dtype=np.uint32)
    np.cumsum(buf, dtype=np.uint32, out=csum[1:])
    total = (csum[cand + nb] - csum[cand]) & 0xFFFF
    stored = _u16(buf, cand + nb)
    ok = total.astype(np.int64) == stored

    starts, lengths = cand[ok], nb[ok]
    # Keep a non-overlapping chain (a valid ensemble could, very rarely,
    # contain bytes forming another checksum-valid record).
    if starts.size > 1 and np.any(starts[1:] < (starts + lengths + 2)[:-1]):
        keep = np.ones(starts.size, dtype=bool)
        next_free = -1
        for i, (s, n) in enumerate(zip(starts.tolist(), lengths.tolist())):
            if s < next_free:
                keep[i] = False
            else:
                next_free = s + n + 2
        starts, lengths = starts[keep], lengths[keep]

    n_bad = 0
    if starts.size:
        # Failed records with the usual ensemble length that do not sit
        # inside a valid ensemble are counted as dropped ensembles.
        usual = np.bincount(lengths).argmax()
        failed = cand[~ok & (nb == usual)]
        inside = np.searchsorted(starts, failed, side="right") - 1
        inside_valid = (inside >= 0) & (failed < (starts + lengths + 2)[np.maximum(inside, 0)])
        n_bad = int(np.sum(~inside_valid))
    return starts, lengths, n_bad


# ------------------------------------------------------------------------- #
# Single-file decoding                                                      #
# ------------------------------------------------------------------------- #
def _block_ids_offsets(buf: np.ndarray, starts: np.ndarray, ndt: int) -> tp.Tuple[np.ndarray, np.ndarray]:
    """
    Read the data-type offsets and IDs of ensembles sharing `ndt` blocks.

    Parameters
    ----------
    buf : numpy.ndarray of uint8
        File content.
    starts : numpy.ndarray of int64
        Ensemble start offsets.
    ndt : int
        Number of data types in these ensembles.

    Returns
    -------
    ids : numpy.ndarray of int64, shape (n, ndt)
        Block IDs; a repeated 0x0000 (VMDAS bug) is replaced by 0x2000.
    offsets : numpy.ndarray of int64, shape (n, ndt)
        Block offsets relative to the ensemble start.
    """
    offsets = np.stack([_u16(buf, starts + 6 + 2 * k) for k in range(ndt)], axis=1)
    ids = np.stack([_u16(buf, starts + offsets[:, k]) for k in range(ndt)], axis=1)
    if ndt > 1:
        # VMDAS sometimes writes the Navigation ID as 0 (FixedLeader is first).
        ids[:, 1:][ids[:, 1:] == ID_FIXED_LEADER] = ID_NAVIGATION
    return ids, offsets


class _FileContent:
    """Raw, undecoded-unit arrays from one PD0 file (internal)."""

    def __init__(self, fname: str, model: str):
        """
        Read and decode every valid ensemble of one PD0 file.

        Parameters
        ----------
        fname : str
            File to read.
        model : str
            Instrument model selecting the leader layouts: 'wh', 'sv',
            'os' or 'bb'.
        """
        self.fname = fname
        buf = np.fromfile(fname, dtype=np.uint8)
        starts, nbytes, self.n_bad_checksum = find_ensembles(buf)
        self.n_junk_bytes = int(buf.size - np.sum(nbytes + 2))
        if starts.size == 0:
            raise PD0FormatError(f"No valid PD0 ensemble found in {fname}.")
        n = starts.size
        self.n = n

        # Group ensembles by layout (number, IDs and offsets of blocks).
        ndt_all = buf[starts + 5].astype(np.int64)
        groups = []  # (indices, ids, offsets, nbytes_min)
        for ndt in np.unique(ndt_all):
            sel = np.flatnonzero(ndt_all == ndt)
            ids, offs = _block_ids_offsets(buf, starts[sel], int(ndt))
            sig, inverse = np.unique(np.concatenate([ids, offs], axis=1), axis=0,
                                     return_inverse=True)
            for k in range(sig.shape[0]):
                idx = sel[inverse.ravel() == k]
                groups.append((idx, sig[k, :ndt].tolist(), sig[k, ndt:].tolist(),
                               int(nbytes[idx].min())))
        groups.sort(key=lambda g: g[0][0])  # first group holds ensemble 0

        # Ping-type selection (Ocean Surveyor): keep the IDs whose least
        # significant bit matches the first Fixed Leader's.
        lsb = groups[0][1][0] & 1

        def block_table(ids, offs, ens_len):
            """Map normalized ID -> (offset, available bytes) for one layout."""
            order = sorted(offs)
            table = {}
            for bid, off in zip(ids, offs):
                if bid < ID_BOTTOM_TRACK:
                    if (bid & 1) != lsb:
                        continue
                    bid &= ~1
                if bid in table:
                    continue
                nxt = [o for o in order if o > off]
                end = nxt[0] if nxt else ens_len
                table[bid] = (off, end - off - 2)
            return table

        tables = [block_table(ids, offs, nb) for _, ids, offs, nb in groups]
        t0 = tables[0]
        if ID_FIXED_LEADER not in t0 or ID_VARIABLE_LEADER not in t0:
            raise PD0FormatError(f"First ensemble of {fname} lacks a Fixed or Variable Leader.")

        # Leader dtypes are trimmed to the first ensemble's block sizes.
        fl_dtype = _trimmed_dtype(FL_LAYOUTS[model], t0[ID_FIXED_LEADER][1])
        vl_dtype = _trimmed_dtype(VL_LAYOUTS[model], t0[ID_VARIABLE_LEADER][1])
        struct_dtypes = {
            ID_FIXED_LEADER: ("FixedLeader", fl_dtype),
            ID_VARIABLE_LEADER: ("VariableLeader", vl_dtype),
            ID_BOTTOM_TRACK: ("BottomTrack", np.dtype(BT_LAYOUT)),
            ID_NAVIGATION: ("Navigation", np.dtype(NAV_LAYOUT)),
            ID_VB_LEADER: ("VBLeader", np.dtype(VB_LEADER_LAYOUT)),
            ID_TRANSFORMATION: ("Transformation", TRANSFORMATION_DTYPE),
        }

        def decode_struct(bid, dtype):
            """Decode one structure for all ensembles; zero where absent."""
            out = np.zeros(n, dtype=dtype)
            found = np.zeros(n, dtype=bool)
            for (idx, _, _, _), table in zip(groups, tables):
                if bid in table:
                    off, avail = table[bid]
                    raw = _gather(buf, starts[idx] + off + 2, dtype.itemsize, avail)
                    out[idx] = raw.view(dtype).ravel()
                    found[idx] = True
            return out, found

        present = set().union(*[set(t) for t in tables])
        self.structs = {}
        for bid, (name, dtype) in struct_dtypes.items():
            if bid in present:
                self.structs[name], found = decode_struct(bid, dtype)
                if bid == ID_BOTTOM_TRACK:
                    # Ensembles without bottom track: bad velocities (masked).
                    for i in range(1, 5):
                        self.structs[name][f"Vel{i}"][~found] = BAD_VELOCITY

        fl0 = self.structs["FixedLeader"][0]
        self.ncells, self.nbeams = int(fl0["NCells"]), int(fl0["NBeams"])
        if np.any(self.structs["FixedLeader"]["NCells"] != self.ncells) or \
                np.any(self.structs["FixedLeader"]["NBeams"] != self.nbeams):
            raise PD0ConfigError(f"The number of cells or beams changes within {fname}.")

        # Profile arrays: (n, ncells, nbeams).
        self.arrays = {}
        shape = (self.ncells, self.nbeams)
        nval = self.ncells * self.nbeams
        for bid, (name, dtype) in PROFILE_BLOCKS.items():
            if bid not in present:
                continue
            dt = np.dtype(dtype)
            fill = BAD_VELOCITY if bid == ID_VELOCITY else 0
            out = np.full((n,) + shape, fill, dtype=dt)
            for (idx, _, _, _), table in zip(groups, tables):
                if bid in table:
                    off, avail = table[bid]
                    if avail < nval * dt.itemsize:  # truncated block: leave fill
                        continue
                    raw = _gather(buf, starts[idx] + off + 2, nval * dt.itemsize, avail)
                    out[idx] = raw.view(dt).reshape((idx.size,) + shape)
            self.arrays[name] = out

        # Sentinel V vertical beam arrays: (n, vb_ncells).
        if "VBLeader" in self.structs:
            self.vb_ncells = int(self.structs["VBLeader"]["NCells"][0])
            for bid, (name, dtype) in VB_BLOCKS.items():
                if bid not in present:
                    continue
                dt = np.dtype(dtype)
                fill = BAD_VELOCITY if bid == ID_VB_VELOCITY else 0
                out = np.full((n, self.vb_ncells), fill, dtype=dt)
                size = self.vb_ncells * dt.itemsize
                for (idx, _, _, _), table in zip(groups, tables):
                    if bid in table:
                        off, avail = table[bid]
                        raw = _gather(buf, starts[idx] + off + 2, size, avail)
                        out[idx] = raw.view(dt).reshape(idx.size, self.vb_ncells)
                self.arrays[name] = out


# ------------------------------------------------------------------------- #
# Conversions to pycurrents-compatible fields                               #
# ------------------------------------------------------------------------- #
def decode_sysconfig(syscfg: int) -> Bunch:
    """
    Decode the Fixed Leader SysCfg word.

    Parameters
    ----------
    syscfg : int
        SysCfg value.

    Returns
    -------
    Bunch
        `angle` (degrees), `kHz`, `convex` (beam pattern) and `up`
        (orientation). A beam-angle code of 3 means a 25-degree Sentinel V,
        which has its own frequency table.
    """
    syscfg = int(syscfg)
    angle = _BEAM_ANGLES[(syscfg >> 8) & 0b11]
    table = _SV_FREQUENCIES_KHZ if angle == 25 else _FREQUENCIES_KHZ
    return Bunch(angle=angle, kHz=table[syscfg & 0b111],
                 convex=bool(syscfg & 0b1000), up=bool(syscfg & 0b10000000))


def decode_coordinate_transform(ex: int) -> Bunch:
    """
    Decode the Fixed Leader EX (coordinate transformation) byte.

    Parameters
    ----------
    ex : int
        EX value.

    Returns
    -------
    Bunch
        `coordsystem` ('beam', 'xyz', 'ship' or 'earth') and the `tilts`,
        `threebeam` and `binmap` flags.
    """
    ex = int(ex)
    return Bunch(coordsystem=_COORDINATE_SYSTEMS[(ex & 0b11000) >> 3],
                 tilts=bool(ex & 4), threebeam=bool(ex & 2), binmap=bool(ex & 1))


def _year(vl: np.ndarray) -> np.ndarray:
    """Four-digit year from the 2-digit Variable Leader year (>80 -> 19xx)."""
    year = vl["Year"].astype(np.int64)
    return np.where(year > 80, year + 1900, year + 2000)


def compute_dday(vl: np.ndarray, yearbase: int) -> np.ndarray:
    """
    Decimal days since January 1st of `yearbase` from the Variable Leader.

    The arithmetic order reproduces pycurrents bit for bit: whole seconds
    divided by 86400, then hundredths added separately.

    Parameters
    ----------
    vl : numpy.ndarray
        Structured Variable Leader array.
    yearbase : int
        Reference year.

    Returns
    -------
    numpy.ndarray of float64
        Decimal days (0 at 00:00 on January 1st of `yearbase`).
    """
    dates = ((_year(vl) - 1970).astype("datetime64[Y]")
             + (vl["Month"].astype(np.int64) - 1).astype("timedelta64[M]")
             ).astype("datetime64[D]") + (vl["Day"].astype(np.int64) - 1).astype("timedelta64[D]")
    days = (dates - np.datetime64(f"{yearbase:04d}-01-01", "D")).astype(np.float64)
    h, m, s, hund = (vl[k].astype(np.float64) for k in ("Hour", "Minute", "Second", "Hundredths"))
    return (days * 86400 + h * 3600 + m * 60 + s) / 86400.0 + hund / 8640000.0


def decode_navigation(nav: np.ndarray, dday: np.ndarray) -> Bunch:
    """
    Decode the VMDAS Navigation block.

    Fix times are taken from the UTC time of day in the block, with the date
    from the ensemble's `dday` (VMDAS dates are unreliable).

    Parameters
    ----------
    nav : numpy.ndarray
        Structured Navigation array.
    dday : numpy.ndarray of float64
        Ensemble times (decimal days).

    Returns
    -------
    Bunch
        `nav_start_txy`, `nav_end_txy` (dday, lon, lat; masked where the fix
        is not updated/valid), `nav_heading` (degrees), `nav_PC_minus_UTC`
        (seconds) and `rawnav` (the structured array).
    """
    flags = nav["Flags"]
    fixmask = np.logical_not(np.logical_and(flags & _NAV_UPDATED, flags & _NAV_PSN_VALID))
    dday_base = np.floor(dday)
    dday_frac = dday - dday_base
    bam4 = 180.0 / 2 ** 31

    def txy(t_key, lon_key, lat_key):
        out = np.ma.zeros((nav.size, 3), np.float64)
        td = nav[t_key] / 864000000.0
        out[:, 0] = dday_base + td + np.round(dday_frac - td)
        out[:, 1] = nav[lon_key] * bam4
        out[:, 2] = nav[lat_key] * bam4
        out[fixmask] = np.ma.masked
        return out

    return Bunch(
        nav_start_txy=txy("UTC_T1", "Lon1_BAM4", "Lat1_BAM4"),
        nav_end_txy=txy("UTC_T2", "Lon2_BAM4", "Lat2_BAM4"),
        nav_heading=np.ma.array(nav["Heading_BAM2"] * (180.0 / 2 ** 15),
                                mask=np.logical_not(flags & _NAV_HEADING_VALID)),
        nav_PC_minus_UTC=np.ma.array(1e-3 * nav["PC_UTC_ms"],
                                     mask=np.logical_not(flags & _NAV_CLOCK_OFFSET_VALID)),
        rawnav=nav,
    )


def _masked_velocity(raw: np.ndarray, multiply: bool = False) -> np.ma.MaskedArray:
    """
    Convert mm/s integers to m/s, masking the bad value.

    Masked elements keep the raw -32768 underneath, as in pycurrents.

    Parameters
    ----------
    raw : numpy.ndarray of int16
        Velocities in mm/s.
    multiply : bool
        Scale by `* 0.001` instead of `/ 1000`. The two differ in the last
        bit for some values; pycurrents divides water-track velocities and
        multiplies bottom-track velocities, and this keeps both bit-equal.

    Returns
    -------
    numpy.ma.MaskedArray of float64
        Velocities in m/s.
    """
    bad = raw == BAD_VELOCITY
    scaled = raw.astype(np.float64) * 0.001 if multiply else raw / 1000.0
    return np.ma.array(np.where(bad, float(BAD_VELOCITY), scaled), mask=bad)


def _decode_bottom_track(bt: np.ndarray) -> tp.Tuple[np.ma.MaskedArray, np.ma.MaskedArray]:
    """
    Bottom-track velocity (m/s) and range (m) for the four beams.

    Parameters
    ----------
    bt : numpy.ndarray
        Structured Bottom Track array.

    Returns
    -------
    bt_vel : numpy.ma.MaskedArray, shape (n, 4)
        Masked where -32768 (raw value kept underneath).
    bt_depth : numpy.ma.MaskedArray, shape (n, 4)
        Range including the MSB byte; masked where 0.
    """
    raw = np.stack([bt[f"Vel{i}"] for i in range(1, 5)], axis=1)
    rng = np.stack([bt[f"RangeMSB{i}"] * 65536.0 + bt[f"Range{i}"] for i in range(1, 5)], axis=1)
    return _masked_velocity(raw, multiply=True), np.ma.masked_equal(rng, 0) * 0.01


# ------------------------------------------------------------------------- #
# Reader                                                                    #
# ------------------------------------------------------------------------- #
class RdiReader:
    """
    Read one or more Teledyne RDI PD0 files.

    Usage
    -----
    data = RdiReader(filenames, sonar="wh").read(start_trim=10, end_trim=5)

    The returned Bunch has the fields of
    `pycurrents.adcp.rdiraw.Multiread.read()`; see `read`.
    """

    def __init__(self, filenames: tp.Union[str, tp.List[str]], sonar: str = "wh",
                 yearbase: int = None):
        """
        Parameters
        ----------
        filenames : str or list of str
            File path, glob expression, or list of them. Files are read in
            sorted order and concatenated.
        sonar : str
            Instrument model: 'wh' (WorkHorse, also RTI files exported to
            PD0), 'sv' (Sentinel V), 'os' (Ocean Surveyor) or 'bb'. Selects
            the Fixed and Variable Leader layouts.
        yearbase : int, optional
            Reference year of `dday`. Default: the year of the first
            ensemble.
        """
        if sonar not in RDI_SONARS:
            raise ValueError(f"sonar must be one of {RDI_SONARS}, not {sonar!r}.")
        self.filenames = get_files_from_expression(filenames)
        self.sonar = sonar
        self.yearbase = yearbase

    def read(self, start_trim: int = None, end_trim: int = None) -> Bunch:
        """
        Read and concatenate the files.

        Parameters
        ----------
        start_trim : int, optional
            Number of ensembles to drop from the start.
        end_trim : int, optional
            Number of ensembles to drop from the end.

        Returns
        -------
        Bunch
            Time-varying fields (first axis: ensemble):
            `vel` (masked, m/s, (time, depth, beam)) and `vel1`..`vel4`,
            `amp`, `cor`, `pg` (and per-beam splits), `bt_vel`, `bt_depth`
            (masked, m/s and m), `dday`, `ens_num`, `num_pings`,
            `temperature` (C), `heading`, `pitch`, `roll` (degrees),
            `XducerDepth` (m), `VL`/`rVL` (raw Variable Leader),
            `fixed_leaders` (raw Fixed Leaders, for configuration checks),
            and when present `vbvel`, `VBCorrelation`, `VBIntensity`,
            `VBPercentGood` (Sentinel V), `trans_matrix` (Sentinel V),
            `nav_start_txy`, `nav_end_txy`, `nav_heading`,
            `nav_PC_minus_UTC`, `rawnav` (VMDAS).
            Configuration: `FL` (first Fixed Leader), `NPings`, `NCells`,
            `NBeams`, `CellSize`, `Pulse`, `Blank`, `Bin1Dist` (m), `dep`
            (bin distances, m), `sysconfig`, `trans`, `pingtype`,
            `yearbase`, `nprofs`, `nbins`, `sonar`.
        """
        for name, value in (("start_trim", start_trim), ("end_trim", end_trim)):
            if value is not None and value < 0:
                raise ValueError(f"{name} must be a positive integer.")

        contents = [_FileContent(f, self.sonar) for f in self.filenames]
        self._log_file_issues(contents)
        self._check_configurations(contents)

        first_fl = contents[0].structs["FixedLeader"]
        yearbase = self.yearbase
        if yearbase is None:
            yearbase = int(_year(contents[0].structs["VariableLeader"][:1])[0])

        def cat(getter):
            parts = [getter(c) for c in contents]
            if any(p is None for p in parts):
                return None
            return np.concatenate(parts)

        nprofs = sum(c.n for c in contents)
        stop = nprofs - end_trim if end_trim else nprofs
        index = slice(start_trim or 0, stop)
        if index.start >= index.stop:
            raise ValueError(f"start_trim + end_trim ({start_trim} + {end_trim}) is "
                             f"greater than or equal to the number of ensembles ({nprofs}).")

        def series(getter):
            arr = cat(getter)
            return None if arr is None else arr[index]

        fixed_leaders = series(lambda c: c.structs["FixedLeader"])
        vl = series(lambda c: c.structs["VariableLeader"])
        n = vl.size

        d = Bunch(sonar=self.sonar)
        fl0 = first_fl[0]
        d.FL = Bunch({k: fl0[k] for k in first_fl.dtype.names})
        d.NPings = int(fl0["NPings"])
        d.NCells = int(fl0["NCells"])
        d.NBeams = int(fl0["NBeams"])
        d.CellSize = float(fl0["CellSize"]) * 0.01
        d.Pulse = float(fl0["Pulse"]) * 0.01
        d.Blank = float(fl0["Blank"]) * 0.01
        d.Bin1Dist = float(fl0["Bin1Dist"]) * 0.01
        d.num_pings = fixed_leaders["NPings"]
        d.fixed_leaders = fixed_leaders
        d.sysconfig = decode_sysconfig(fl0["SysCfg"])
        d.trans = decode_coordinate_transform(fl0["EX"])
        d.dep = np.arange(d.NCells) * d.CellSize + d.Bin1Dist
        d.pingtype = "bb"
        if self.sonar == "os":
            d.pingtype = {1: "bb", 2: "bb", 10: "nb"}.get(int(fl0["SPM"]), "bb")
        d.yearbase = yearbase

        d.VL = vl
        d.rVL = vl.view(np.recarray)
        d.dday = compute_dday(vl, yearbase)
        d.ens_num = vl["EnsNum"] + vl["EnsNumMSB"].astype(np.int64) * 65536
        d.temperature = vl["Temperature"].astype(float) * 0.01
        d.heading = vl["Heading"].astype(float) * 0.01
        d.pitch = vl["Pitch"].astype(float) * 0.01
        d.roll = vl["Roll"].astype(float) * 0.01
        d.XducerDepth = vl["XducerDepth"].astype(float) * 0.1

        vel = series(lambda c: c.arrays.get("vel"))
        if vel is not None:
            d.vel = _masked_velocity(vel)
            d.split("vel")
        vbvel = series(lambda c: c.arrays.get("vbvel"))
        if vbvel is not None:
            d.vbvel = _masked_velocity(vbvel)
        for name in ("VBIntensity", "VBCorrelation", "VBPercentGood"):
            arr = series(lambda c: c.arrays.get(name))
            if arr is not None:
                d[name] = arr
        for name in ("amp", "cor"):
            arr = series(lambda c: c.arrays.get(name))
            if arr is not None:
                d[name] = arr
                d.split(name)

        bt = series(lambda c: c.structs.get("BottomTrack"))
        if bt is not None:
            d.bt_vel, d.bt_depth = _decode_bottom_track(bt)
        else:
            d.bt_vel = np.ma.zeros((n, d.NBeams), dtype=float)
            d.bt_vel.mask = True
            d.bt_depth = d.bt_vel.copy()

        nav = series(lambda c: c.structs.get("Navigation"))
        if nav is not None:
            d.update(decode_navigation(nav, d.dday))

        pg = series(lambda c: c.arrays.get("pg"))
        if pg is not None:
            d.pg = pg
            d.split("pg")

        tm = series(lambda c: c.structs.get("Transformation"))
        if tm is not None:
            d.trans_matrix = tm["matrix"] * 1e-4
            d.split("trans_matrix")

        d.nprofs = n
        d.nbins = d.NCells
        return d

    def _log_file_issues(self, contents: tp.List[_FileContent]):
        """Log ensembles dropped for bad checksums and skipped bytes."""
        for c in contents:
            if c.n_bad_checksum:
                l.warning(f"{Path(c.fname).name}: {c.n_bad_checksum} ensemble(s) failed the "
                          f"checksum and were dropped.")
            if c.n_junk_bytes:
                l.log(f"{Path(c.fname).name}: {c.n_junk_bytes} byte(s) outside valid "
                      f"ensembles were skipped.")

    @staticmethod
    def _check_configurations(contents: tp.List[_FileContent]):
        """
        Raise if files differ in cells, beams, cell size, blank or pulse.

        Parameters
        ----------
        contents : list of _FileContent
            Decoded files, in reading order.
        """
        def config(c):
            fl = c.structs["FixedLeader"][0]
            cell = float(fl["CellSize"]) * 0.01
            pulse = float(fl["Pulse"]) * 0.01
            pulse = round(round(pulse / cell, 1) * cell, 3) if cell else pulse
            return (c.ncells, c.nbeams, cell, float(fl["Blank"]) * 0.01, pulse)

        configs = [config(c) for c in contents]
        if len(set(configs)) > 1:
            lines = [f"  {Path(c.fname).name}: ncells={k[0]} nbeams={k[1]} cell={k[2]} m "
                     f"blank={k[3]} m pulse={k[4]} m" for c, k in zip(contents, configs)]
            raise PD0ConfigError("Files have different configurations and cannot be "
                                 "concatenated:\n" + "\n".join(lines))


def _main():
    """Command-line summary of PD0 files."""
    parser = argparse.ArgumentParser(description="Summarize Teledyne RDI PD0 file(s).")
    parser.add_argument("files", nargs="+", help="PD0 file(s) or glob expression(s)")
    parser.add_argument("--sonar", default="wh", choices=RDI_SONARS)
    parser.add_argument("--yearbase", type=int, default=None)
    args = parser.parse_args()
    t0 = _time.perf_counter()
    reader = RdiReader(args.files, sonar=args.sonar, yearbase=args.yearbase)
    d = reader.read()
    dt = _time.perf_counter() - t0
    print(f"{len(reader.filenames)} file(s), {d.nprofs} ensembles, {d.nbins} bins, "
          f"{d.NBeams} beams, {d.sysconfig.kHz} kHz, {d.trans.coordsystem} coordinates, "
          f"{'up' if d.sysconfig.up else 'down'}-looking; read in {dt:.3f} s")
    extras = [k for k in ("vbvel", "rawnav", "trans_matrix") if k in d]
    if not np.ma.getmaskarray(d.bt_vel).all():
        extras.insert(0, "bt_vel")
    print("blocks:", ", ".join(extras) if extras else "profile only")


if __name__ == "__main__":
    _main()
