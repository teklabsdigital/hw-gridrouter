# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""gridrouter trace files (.grtrace), format versions 1.0 and 2.0.

The format is specified in docs/TRACE_FORMAT.md; this module follows it and
nothing else.  Version 2.0 (spec section 18) records routers with 2 to 8
layers and per-net settings: it changes the RUN, GRDS and SRCH layouts and
adds NSET, LOCK, CLSS, PLNE, FIXD, RSRV, RLSE and BVIA (TAGS2; CLSS and the class fields of
NSET, SRCH, CMIT, VIA, PAD and GRDS only for a router with net classes, section 18.13; PLNE, the
SRCH links fields and NSET bit 2 only for a router with links layers or planes, section 18.14;
FIXD only for a router with fixed copper, section 18.15; RSRV and RLSE only for reservations,
section 18.16; BVIA only for block_vias, section 18.17); every other chunk is packed and
parsed as in 1.0.  The module
holds:

  * payload packers, one per chunk tag (``pack(tag, fields, major=1)``), and
    ``TraceWriter``, the low-level chunk writer (one write and one flush per
    chunk, so a reader can follow a growing file; ``major`` sets the header);
  * ``BoardWriter``, which builds a ``BRD `` payload from plain values (no
    pcbnew; gridrouter/kicad_trace.py or a synthetic board feeds it);
  * ``TraceReader`` / ``read_trace``, which parse every 1.0 and 2.0 chunk into plain
    objects (``types.SimpleNamespace`` with the field names of the spec),
    skip unknown tags, ignore trailing payload bytes, report corrupt chunks
    and stop quietly at a chunk that is not completely written yet;
  * ``replay`` (copper state, spec section 8) and ``check`` (id sequences,
    order guarantees and bounds, sections 3.4, 4.1, 6 and 10; errors and
    warnings at the levels of section 10);
  * a command line:

        python3 -m gridrouter.tracefile summary FILE
        python3 -m gridrouter.tracefile dump FILE
        python3 -m gridrouter.tracefile check FILE     # exit 1 on errors; warnings only: 0

Standard library only, Python 3.9 compatible.
"""
import array
import math
import os
import struct
import sys
import time
from types import SimpleNamespace

__all__ = ["MAGIC", "MAJOR", "MINOR", "MAJORS", "NONE32", "BLOCK", "TAGS", "TAGS2", "TraceWriter",
           "BoardWriter",
           "TraceReader", "read_trace", "pack", "parse", "replay", "check", "summary",
           "CorruptChunk"]

MAGIC = b"GRTRACE\0"
MAJOR, MINOR = 1, 0             # the default version a writer writes
MAJORS = (1, 2)                 # the major versions this module reads and writes
MAX_LAYERS = MAX_LEVELS = 8     # RUN nl, nlev bounds in 2.0 (RT_MAXL, RT_MAXLEV)
NONE32 = 0xFFFFFFFF
BLOCK = 1 << 30
MAX_SIDE = 8192                 # largest RUN nx, ny: the router's RT_MAXSIDE (spec 3.4)

HEADER = struct.Struct("<8sHHId")           # 24 bytes
CHUNK = struct.Struct("<4sId")              # 16 bytes

TAGS = ("RUN ", "NETS", "PAD ", "RECT", "DISC", "VIA ", "SNAP", "GRDS", "RNB ", "RNE ",
        "SRCH", "CMIT", "RBLD", "RIP ", "DROP", "MARK", "ROUT", "BRD ", "END ")
TAGS2 = TAGS[:-1] + ("NSET", "LOCK", "CLSS", "PLNE", "FIXD", "RSRV", "RLSE", "BVIA",
                     "END ")                # 2.0: + NSET (18.11), LOCK (18.12), CLSS (18.13),
#                                    PLNE (18.14), FIXD (18.15), RSRV, RLSE (18.16), BVIA (18.17)

# SRCH flags (7.11)
S_WIDE, S_HAS_GOAL, S_HAS_MAX, S_VIA_GOAL, S_RELAX, S_FOUND, S_NEW_VIA, S_HAS_COSTS, \
    S_ERROR, S_HAS_TRACE = (1 << k for k in range(10))
# RUN flags (7.1)
R_STRICT, R_SKIP_JOINED, R_EDGE_MARGIN = 1, 2, 4
# CMIT flags (7.12)
C_WIDE, C_END_VIA, C_SKIP_JOINED = 1, 2, 4

# BRD record kinds (7.18)
POLYSET, HOLE, PADINFO, TRACK, VIA, TEXT = 1, 2, 3, 4, 5, 6
ROLE_PAD, ROLE_GRAPHIC, ROLE_TEXT, ROLE_ZONE_FILL, ROLE_ZONE_OUTLINE, ROLE_OUTLINE, \
    ROLE_RULE_AREA = range(7)

_BIG = sys.byteorder == "big"

_RUN = struct.Struct("<17iI12d")
_RUN2 = struct.Struct("<17iI12dii")         # 2.0: + nl, nlev
_PAD = struct.Struct("<iI10d")
_RECT = struct.Struct("<IiII6d")
_DISC = struct.Struct("<6i")
_VIA = struct.Struct("<IiiiiIII")
_RNB = struct.Struct("<IiIiII")
_RNB_PAD = struct.Struct("<ddII")
_RNE = struct.Struct("<IiiIII")
_SRCH = struct.Struct("<IIIiIiiiqqqdIIIIIIII")
_SRCH2 = struct.Struct("<IIIiIiiiqqqdIIIIIIIIiiIiqIIII")     # 2.0: + the query, status
_GRDS2 = struct.Struct("<IIII")
_NSET = struct.Struct("<iIiI")             # 2.0 (18.11)
_LOCK = struct.Struct("<iI")               # 2.0 (18.12)
_NSET_CLS = struct.Struct("<iI")           # 2.0, class sessions: + cls, reserved (18.13)
_CLSS = struct.Struct("<IIIIiI5d")         # 2.0 (18.13)
_CLSS_CLASS = struct.Struct("<5d4i")
_SRCH_LINKS = struct.Struct("<IIII")       # 2.0, PLNE sessions: SRCH at 136 (18.14)
_PLNE = struct.Struct("<IIII")             # 2.0 (18.14)
_PLNE_ENT = struct.Struct("<iiIIddddii")
_FIXD = struct.Struct("<iIiiII6d")         # 2.0 (18.15)
_RSRV = struct.Struct("<iiIIIIiiiiIIII4d")  # 2.0 (18.16)
_RLSE = struct.Struct("<ii")
_BVIA = struct.Struct("<iIiiii4d")          # 2.0 (18.17)
_VIA_CLS = struct.Struct("<iI")            # 2.0, class sessions: + cls, reserved (18.13)
_PAD_EXT = struct.Struct("<Ii")            # 2.0: + pflags, cls (18.13)
_CMIT = struct.Struct("<IiIiIIIIIId")
_STUB = struct.Struct("<II5d")
_IJ = struct.Struct("<ii")
_RIP = struct.Struct("<iIII")
_DROP = struct.Struct("<iIq")
_ROUT_SEG = struct.Struct("<Ii5d")
_ROUT_VIA = struct.Struct("<ddiI")
_END = struct.Struct("<IIIiqqd")
_BRD = struct.Struct("<dii")
_FP = struct.Struct("<diiII")
_POLY = struct.Struct("<iiiIII")
_HOLE = struct.Struct("<iiiidIIii")
_PADINFO = struct.Struct("<iiiiI")
_7I = struct.Struct("<7i")
_TEXT = struct.Struct("<iiiid")

assert (_RUN.size, _PAD.size, _RECT.size, _DISC.size, _VIA.size, _SRCH.size, _CMIT.size,
        _STUB.size, _END.size, _HOLE.size, _FP.size) == (168, 88, 64, 24, 32, 96, 48, 48, 40,
                                                         40, 24)
assert (_RUN2.size, _SRCH2.size, _NSET.size, _LOCK.size) == (176, 136, 16, 8)
assert (_CLSS.size, _CLSS_CLASS.size) == (64, 56)
assert (_PLNE.size, _PLNE_ENT.size, _SRCH2.size + _SRCH_LINKS.size) == (16, 56, 152)
assert _FIXD.size == 72
assert (_RSRV.size, _RLSE.size, _BVIA.size) == (88, 8, 56)
SRCH_LINKS_LEN = 152                    # SRCH fixed_len with links_mask, nseed, nvban (18.14)
# NSET nflags (18.14), PLNE eflags (18.14)
N_NO_LINKS = 4
E_LINKS, E_PLANE = 1, 2
# SRCH qflags (18.5); NSET nflags (18.11, 18.13)
Q_NO_VIA = 1
N_NO_VIA = 1
N_ALLOW_FALLBACK = 2
N_MAX_RIPS = 8                          # NSET nflags: the net's own rip budget in max_rips (18.11)
# CLSS cflags, PAD pflags (18.13)
C_EDGE_SAFE, C_MERGE_LEVELS = 1, 2
P_ALLOW_VIAS = 1
MAX_PLANES = 8
# LOCK op (18.12)
L_UNLOCK, L_LOCK = 0, 1
# FIXD kind (18.15)
F_SEGMENT, F_VIA = 0, 1
FIXD_KINDS = ("segment", "via")
# RSRV kind and rflags (18.16)
RSRV_KINDS = ("cells", "area")
R_USED, R_SNAPPED = 1, 2
LAYER_MODES = ("route", "links", "none")    # RUN layer_mode values (18.2)


class CorruptChunk(ValueError):
    """A complete chunk whose payload is too short for its fields (spec 3.3)."""


# -- scalar / array helpers -----------------------------------------------------
def _u32(v):
    return int(v) & 0xFFFFFFFF


def pack_str(s):
    """`str`: u32 byte count, UTF-8 bytes, zero padding to a multiple of 4."""
    if isinstance(s, (bytes, bytearray)):
        b = bytes(s)
    else:
        b = str(s).encode("utf-8", errors="replace")
    return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)


def le_array(typecode, values):
    """Little-endian bytes of values as a 4-byte (i / I) or 1-byte (B) array.

    values may be bytes (taken as they are), an array.array, a ctypes array or
    any iterable of ints.  An "i" array may be written where the spec says
    u32 (cells): the bytes are the same for every value >= 0."""
    if isinstance(values, (bytes, bytearray)):
        return bytes(values)
    if isinstance(values, array.array) and values.itemsize == array.array(typecode).itemsize \
            and values.typecode in ("i", "I", "l", "L", "b", "B"):
        a = values
    else:
        try:
            mv = memoryview(values)         # ctypes arrays: copy the native bytes
        except TypeError:
            mv = None
        if mv is not None and mv.itemsize == array.array(typecode).itemsize:
            a = array.array(typecode)
            a.frombytes(mv.cast("B"))
        else:
            a = array.array(typecode, values)
    if _BIG and a.itemsize > 1:
        a = array.array(a.typecode, a)
        a.byteswap()
    return a.tobytes()


def _from_le(typecode, b):
    a = array.array(typecode)
    a.frombytes(b)
    if _BIG and a.itemsize > 1:
        a.byteswap()
    return a


def _layer_mask(layers):
    m = 0
    for layer in layers:
        m |= 1 << int(layer)
    return m & 0xFFFFFFFF


def _pad8(b):
    return b + b"\0" * (-len(b) % 8)


def _align8(b):
    """bytearray b grows by 4 zero bytes if its length is not a multiple of 8."""
    if len(b) & 7:
        b += b"\0" * 4


def _g(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


# -- payload packers ------------------------------------------------------------
def pack(tag, f, major=1):
    """Payload bytes of chunk `tag` from the fields in f (dict or namespace) with
    the field names of the spec; counts (nd, npads, nsrc, ...) are derived from
    the lists.  major: the file's version (RUN, GRDS and SRCH differ in 2.0).
    The inverse of parse()."""
    if major not in MAJORS:
        raise ValueError("trace format major version %r: only %s" % (major, MAJORS))
    fn = (_PACKERS2 if major == 2 else _PACKERS).get(tag) or _PACKERS.get(tag)
    if fn is None:
        raise ValueError("no packer for tag %r" % tag)
    return fn(f)


def _pack_run(f):
    dirs = [tuple(d) for d in _g(f, "dirs")]
    nd = len(dirs)
    rt, rw, rv = _g(f, "r_track"), _g(f, "r_wide"), _g(f, "r_via")
    pc, em = _g(f, "pad_clear"), _g(f, "edge_margin")
    head = _RUN.pack(
        _g(f, "nx"), _g(f, "ny"), nd, _g(f, "block", BLOCK), _g(f, "via_cost"), _g(f, "rip_cost"),
        _g(f, "max_rips"), _g(f, "h_max"), _g(f, "h_min"), _g(f, "h_off"),
        rt[0], rt[1], rw[0], rw[1], rv[0], rv[1], _g(f, "r_via_space"), _u32(_g(f, "flags", 0)),
        _g(f, "cell"), _g(f, "origin_x", 0.0), _g(f, "origin_y", 0.0), _g(f, "track"),
        _g(f, "track_wide"), pc[0], pc[1], _g(f, "pad_novia"), em[0], em[1],
        _g(f, "via_dia", 0.60), _g(f, "via_drill", 0.30))
    step = _g(f, "step")
    turn = _g(f, "turn")
    flat_dirs = []
    for d in dirs:
        flat_dirs += [int(d[0]), int(d[1]), int(d[2]) if len(d) > 2 else 0]
    flat_step = [int(v) for v in step[0]] + [int(v) for v in step[1]]
    flat_turn = [-1 if t is None else int(t) for row in turn for t in row]
    if len(flat_step) != 2 * nd or len(flat_turn) != (nd + 1) * nd:
        raise ValueError("RUN: step / turn do not match dirs")
    names = _g(f, "layer_name", ("F.Cu", "B.Cu"))
    return (head + le_array("i", flat_dirs) + le_array("i", flat_step) + le_array("i", flat_turn)
            + pack_str(_g(f, "producer", "")) + pack_str(names[0]) + pack_str(names[1]))


def _pack_run2(f):
    dirs = [tuple(d) for d in _g(f, "dirs")]
    nd = len(dirs)
    names = list(_g(f, "layer_name"))
    nl = len(names)
    nlev = _g(f, "nlev", 2)
    rt, rw, rv = _g(f, "r_track"), _g(f, "r_wide"), _g(f, "r_via")
    pc, em = _g(f, "pad_clear"), _g(f, "edge_margin")
    head = _RUN2.pack(
        _g(f, "nx"), _g(f, "ny"), nd, _g(f, "block", BLOCK), _g(f, "via_cost"), _g(f, "rip_cost"),
        _g(f, "max_rips"), _g(f, "h_max"), _g(f, "h_min"), _g(f, "h_off"),
        rt[0], rt[1], rw[0], rw[1], rv[0], rv[1], _g(f, "r_via_space"), _u32(_g(f, "flags", 0)),
        _g(f, "cell"), _g(f, "origin_x", 0.0), _g(f, "origin_y", 0.0), _g(f, "track"),
        _g(f, "track_wide"), pc[0], pc[1], _g(f, "pad_novia"), em[0], em[1],
        _g(f, "via_dia", 0.60), _g(f, "via_drill", 0.30), nl, nlev)
    flat_dirs = []
    for d in dirs:
        flat_dirs += [int(d[0]), int(d[1]), int(d[2]) if len(d) > 2 else 0]
    step = [list(row) for row in _g(f, "step")]
    cost = [list(row) for row in _g(f, "layer_cost")]
    modes = list(_g(f, "layer_mode"))
    flat_turn = [-1 if t is None else int(t) for row in _g(f, "turn") for t in row]
    if len(step) != nl or any(len(row) != nd for row in step):
        raise ValueError("RUN: step must have one row of nd per layer")
    if len(cost) != nl or any(len(row) != nl for row in cost) or len(modes) != nl:
        raise ValueError("RUN: layer_cost (nl x nl) and layer_mode (nl) must match layer_name")
    if len(flat_turn) != (nd + 1) * nd:
        raise ValueError("RUN: turn does not match dirs")
    modes = [LAYER_MODES.index(m) if isinstance(m, str) else int(m) for m in modes]
    return (head + le_array("i", flat_dirs) + le_array("i", [int(v) for row in step for v in row])
            + le_array("i", flat_turn) + le_array("i", [int(v) for row in cost for v in row])
            + le_array("I", modes) + pack_str(_g(f, "producer", ""))
            + b"".join(pack_str(n) for n in names))


def _pack_nets(f):
    entries = list(_g(f, "entries"))
    out = bytearray(struct.pack("<I", len(entries)))
    for code, name in entries:
        out += struct.pack("<i", code) + pack_str(name)
    return bytes(out)


def _pack_pad(f):
    out = _PAD.pack(*[_g(f, k) for k in ("net", "layers", "power", "cx", "cy", "x0", "y0", "x1",
                                         "y1", "d_t", "d_w", "d_novia")])
    if _g(f, "cls") is not None or _g(f, "pflags"):        # 2.0: class or allow_vias (18.13)
        cls = _g(f, "cls")
        out += _PAD_EXT.pack(_u32(_g(f, "pflags", 0)), -1 if cls is None else cls)
    return out


def _pack_rect(f):
    return _RECT.pack(*[_g(f, k) for k in ("op", "net", "layers", "levels", "x0", "y0", "x1", "y1",
                                           "d_t", "d_w")])


def _pack_disc(f):
    return _DISC.pack(*[_g(f, k) for k in ("net", "layer", "i", "j", "r_t", "r_w")])


def _pack_via(f):
    out = _VIA.pack(_u32(_g(f, "copper_id")), _g(f, "net"), _g(f, "i"), _g(f, "j"), _g(f, "power"),
                    _g(f, "added"), _g(f, "ctx"), _u32(_g(f, "route_id")))
    if _g(f, "cls") is not None:            # 2.0, class sessions (18.13)
        out += _VIA_CLS.pack(_g(f, "cls"), 0)
    return out


def _pack_snap(f):
    return struct.pack("<I", 0)


def _pack_grds(f):
    nc = _g(f, "nc")
    parts = [struct.pack("<II", _g(f, "which"), nc), pack_str(_g(f, "label", ""))]
    for k in ("T0", "T1", "W0", "W1"):
        b = le_array("i", _g(f, k))
        if len(b) != 4 * nc:
            raise ValueError("GRDS: %s has %d bytes, expected %d" % (k, len(b), 4 * nc))
        parts.append(b)
    nv = le_array("B", _g(f, "novia"))
    if len(nv) != nc:
        raise ValueError("GRDS: novia has %d bytes, expected %d" % (len(nv), nc))
    parts.append(nv)
    return b"".join(parts)


def _pack_grds2(f):
    nc, nl, nlev = _g(f, "nc"), _g(f, "nl"), _g(f, "nlev")
    grids = list(_g(f, "grids"))
    if len(grids) != nl * nlev:
        raise ValueError("GRDS: %d grids, expected nl * nlev = %d" % (len(grids), nl * nlev))
    parts = [_GRDS2.pack(_g(f, "which"), nc, nl, nlev), pack_str(_g(f, "label", ""))]
    for k, g in enumerate(grids):
        b = le_array("i", g)
        if len(b) != 4 * nc:
            raise ValueError("GRDS: grid %d has %d bytes, expected %d" % (k, len(b), 4 * nc))
        parts.append(b)
    nv = le_array("B", _g(f, "novia"))
    if len(nv) != nc:
        raise ValueError("GRDS: novia has %d bytes, expected %d" % (len(nv), nc))
    parts.append(nv)
    for k, p in enumerate(_g(f, "planes", None) or ()):    # class sessions: planes 1.. (18.13)
        b = le_array("B", p)
        if len(b) != nc:
            raise ValueError("GRDS: plane %d has %d bytes, expected %d" % (k + 1, len(b), nc))
        parts.append(b)
    return b"".join(parts)


def _pack_rnb(f):
    pads = list(_g(f, "pads"))
    out = bytearray(_RNB.pack(_u32(_g(f, "route_id")), _g(f, "net"), _g(f, "wide"), _g(f, "power"),
                              len(pads), 0))
    for cx, cy, layers, ncells in pads:
        out += _RNB_PAD.pack(cx, cy, layers, _u32(ncells))
    out += pack_str(_g(f, "name"))
    labels = list(_g(f, "labels"))
    if len(labels) != len(pads):
        raise ValueError("RNB: one label per pad")
    for s in labels:
        out += pack_str(s)
    return bytes(out)


def _pack_rne(f):
    ripped, failed = list(_g(f, "ripped")), list(_g(f, "failed"))
    out = bytearray(_RNE.pack(_u32(_g(f, "route_id")), _g(f, "net"), _g(f, "rips_after"),
                              len(ripped), len(failed), _g(f, "status")))
    for s in ripped + failed:
        out += pack_str(s)
    return bytes(out)


def _pack_srch(f):
    src = le_array("I", _g(f, "src", b""))
    tgt = le_array("I", _g(f, "tgt", b""))
    path = le_array("I", _g(f, "path", b""))
    enc = _g(f, "enc", 0)
    flags = _u32(_g(f, "flags", 0))
    if enc == 0:
        tc = le_array("I", _g(f, "trace_cell", b""))
        td = le_array("i", _g(f, "trace_d", b"")) if flags & S_HAS_COSTS else b""
        ntrace = len(tc) // 4
        if td and len(td) != len(tc):
            raise ValueError("SRCH: trace_d and trace_cell differ in length")
        tail = tc + td
    else:
        ntrace = _g(f, "ntrace", 0)
        tail = bytes(_g(f, "trace_raw", b""))
    head = _SRCH.pack(
        _u32(_g(f, "search_id")), _u32(_g(f, "route_id", NONE32)), _g(f, "ctx", 0), _g(f, "net"),
        flags, _g(f, "gi", 0), _g(f, "gj", 0), _g(f, "rips_at_call", 0), _g(f, "max_cost", -1),
        _g(f, "cost", -1), _g(f, "expanded", -1), _g(f, "duration_s", 0.0),
        len(src) // 4, len(tgt) // 4, len(path) // 4, ntrace, _u32(_g(f, "ntrace_total", ntrace)),
        _u32(_g(f, "repeat_of", NONE32)), enc, 0)
    return b"".join((head, src, tgt, path, tail))


def _pack_srch2(f):
    src = le_array("I", _g(f, "src", b""))
    tgt = le_array("I", _g(f, "tgt", b""))
    ban = le_array("I", _g(f, "ban", b""))
    links = _g(f, "links_mask") is not None     # PLNE sessions (18.14): 152-byte fixed part
    vban = le_array("I", _g(f, "vban", b"")) if links else b""
    seed = le_array("I", _g(f, "seed", b"")) if links else b""
    path = le_array("I", _g(f, "path", b""))
    enc = _g(f, "enc", 0)
    flags = _u32(_g(f, "flags", 0))
    if enc == 0:
        tc = le_array("I", _g(f, "trace_cell", b""))
        td = le_array("i", _g(f, "trace_d", b"")) if flags & S_HAS_COSTS else b""
        ntrace = len(tc) // 4
        if td and len(td) != len(tc):
            raise ValueError("SRCH: trace_d and trace_cell differ in length")
        tail = tc + td
    else:
        ntrace = _g(f, "ntrace", 0)
        tail = bytes(_g(f, "trace_raw", b""))
    head = _SRCH2.pack(
        _u32(_g(f, "search_id")), _u32(_g(f, "route_id", NONE32)), _g(f, "ctx", 0), _g(f, "net"),
        flags, _g(f, "gi", 0), _g(f, "gj", 0), _g(f, "rips_at_call", 0), _g(f, "max_cost", -1),
        _g(f, "cost", -1), _g(f, "expanded", -1), _g(f, "duration_s", 0.0),
        len(src) // 4, len(tgt) // 4, len(path) // 4, ntrace, _u32(_g(f, "ntrace_total", ntrace)),
        _u32(_g(f, "repeat_of", NONE32)), enc, SRCH_LINKS_LEN if links else _SRCH2.size,
        _g(f, "level", 0), _g(f, "via_level", 1), _u32(_g(f, "layer_mask", NONE32)),
        _g(f, "via_cost", -1), _g(f, "max_expand", 0), len(ban) // 4,
        _u32(_g(f, "status", NONE32)), _u32(_g(f, "qflags", 0)), _u32(_g(f, "via_plane", 0)))
    if links:
        head += _SRCH_LINKS.pack(_u32(_g(f, "links_mask")), len(seed) // 4, len(vban) // 4, 0)
    return b"".join((head, src, tgt, ban, vban, seed, path, tail))


def _pack_cmit(f):
    stubs, vias = list(_g(f, "stubs")), list(_g(f, "vias"))
    path = le_array("I", _g(f, "path"))
    out = bytearray(_CMIT.pack(_u32(_g(f, "copper_id")), _g(f, "net"), _u32(_g(f, "flags")),
                               _g(f, "power"), _g(f, "ctx"), _u32(_g(f, "route_id")),
                               len(path) // 4, len(stubs), len(vias), _u32(_g(f, "cls", 0)),
                               _g(f, "width_mm")))
    for layer, x0, y0, x1, y1, w in stubs:
        out += _STUB.pack(layer, 0, x0, y0, x1, y1, w)
    for i, j in vias:
        out += _IJ.pack(i, j)
    out += path
    return bytes(out)


def _pack_rbld(f):
    nets, names = list(_g(f, "nets")), list(_g(f, "names"))
    if len(nets) != len(names):
        raise ValueError("RBLD: one net per name")
    out = bytearray(struct.pack("<II", _u32(_g(f, "route_id")), len(names)))
    out += le_array("i", nets)
    for s in names:
        out += pack_str(s)
    return bytes(out)


def _pack_rip(f):
    removed = list(_g(f, "removed"))
    return (_RIP.pack(_g(f, "net"), _g(f, "ctx"), _u32(_g(f, "route_id")), len(removed))
            + le_array("I", removed))


def _pack_drop(f):
    return (_DROP.pack(_g(f, "net"), _g(f, "ok"), _g(f, "max_cost")) + pack_str(_g(f, "name"))
            + pack_str(_g(f, "pad_label")))


def _pack_mark(f):
    return struct.pack("<I", _g(f, "level")) + pack_str(_g(f, "text"))


def _pack_rout(f):
    segs, vias = list(_g(f, "segs")), list(_g(f, "vias"))
    out = bytearray(struct.pack("<II", len(segs), len(vias)))
    for layer, net, x0, y0, x1, y1, w in segs:
        out += _ROUT_SEG.pack(layer, net, x0, y0, x1, y1, w)
    for x, y, net in vias:
        out += _ROUT_VIA.pack(x, y, net, 0)
    return bytes(out)


def _pack_end(f):
    failed = list(_g(f, "failed"))
    out = bytearray(_END.pack(_g(f, "searches"), _g(f, "routes"), len(failed), _g(f, "rips"),
                              _g(f, "expanded_total"), _g(f, "trace_entries"), _g(f, "wall_s")))
    for name, label in failed:
        out += pack_str(name) + pack_str(label)
    return bytes(out)


def _pack_brd(f):
    if isinstance(f, BoardWriter):
        return f.payload()
    return BoardWriter.from_fields(f).payload()


_PACKERS = {"RUN ": _pack_run, "NETS": _pack_nets, "PAD ": _pack_pad, "RECT": _pack_rect,
            "DISC": _pack_disc, "VIA ": _pack_via, "SNAP": _pack_snap, "GRDS": _pack_grds,
            "RNB ": _pack_rnb, "RNE ": _pack_rne, "SRCH": _pack_srch, "CMIT": _pack_cmit,
            "RBLD": _pack_rbld, "RIP ": _pack_rip, "DROP": _pack_drop, "MARK": _pack_mark,
            "ROUT": _pack_rout, "BRD ": _pack_brd, "END ": _pack_end}
def _pack_nset(f):
    out = _NSET.pack(_g(f, "net"), _u32(_g(f, "nflags", 0)), _g(f, "via_cost", -1),
                     _u32(_g(f, "max_rips", 0)))
    if _g(f, "cls") is not None:            # class sessions (18.13)
        out += _NSET_CLS.pack(_g(f, "cls"), 0)
    return out


def _pack_clss(f):
    """CLSS (18.13) from a gridrouter.class_table() result (or a dict / namespace with its
    names: names, default, cls, levels, planes, zone, edge, rules, nlev, edge_safe,
    merge_levels)."""
    names = list(_g(f, "names"))
    cls, planes, zone = _g(f, "cls"), list(_g(f, "planes")), list(_g(f, "zone"))
    nlev, edge, ru, levels = _g(f, "nlev"), _g(f, "edge"), _g(f, "rules"), list(_g(f, "levels"))
    idx = {n: k for k, n in enumerate(names)}
    if len(zone) != len(planes) or len(levels) != nlev or (edge is not None and len(edge) != nlev):
        raise ValueError("CLSS: zone / levels / edge do not match planes and nlev")

    def opt(v):
        return -1.0 if v is None else float(v)
    out = bytearray(_CLSS.pack(
        len(names), nlev, len(planes),
        (C_EDGE_SAFE if _g(f, "edge_safe") else 0) | (C_MERGE_LEVELS if _g(f, "merge_levels") else 0),
        idx[_g(f, "default")], 0, float(ru["hole_clearance"]), float(ru["hole_to_hole"]),
        float(ru["via_pad_dist"]), opt(ru.get("edge_clearance")), opt(ru.get("pad_clearance"))))
    for (dia, drill), z in zip(planes, zone):
        out += struct.pack("<3d", dia, drill, z)
    out += struct.pack("<%dd" % nlev, *(edge if edge is not None else [0.0] * nlev))
    for n in names:
        c = cls[n]
        rows = (c["pad_margin"], c["rad_track"], c["rad_via"])
        if any(len(x) != nlev for x in rows) or len(c["rad_space"]) != len(planes):
            raise ValueError("CLSS: class %r: a row does not match nlev / nplanes" % (n,))
        out += _CLSS_CLASS.pack(c["track"], c["clearance"], c["via_dia"], c["drill"], c["h_via"],
                                -1 if c["fallback"] is None else idx[c["fallback"]], c["level"],
                                c["via_level"], c["plane"])
        out += struct.pack("<%dd" % nlev, *c["pad_margin"])
        out += le_array("i", list(c["rad_track"]) + list(c["rad_via"]) + list(c["rad_space"]))
        _align8(out)
    out += le_array("I", [(1 if lv["track"] else 0) | (2 if lv["via"] else 0) for lv in levels])
    for n in names:
        out += pack_str(n)
    return bytes(out)


def _pack_lock(f):
    return _LOCK.pack(_g(f, "net"), _u32(_g(f, "op")))


def _pack_plne(f):
    """PLNE (18.14): link_retries, nkind and entries, each a dict / namespace with layer,
    plane_net (0: none), link_max, min_neck, clearance (None), antipad (None: derived,
    "class": per class, else mm), link_r2, neck_lo2, neck_hi2, and per eflags bit: area (bytes of nc,
    None: not a links layer), cut_track, cut_via, pad_margin (nkind each) and outline."""
    ents = list(_g(f, "entries"))
    nk = _g(f, "nkind")
    out = bytearray(_PLNE.pack(len(ents), _u32(_g(f, "link_retries")), nk, 0))
    for e in ents:
        area, pn = _g(e, "area"), _g(e, "plane_net", 0)
        ef = (E_LINKS if area is not None else 0) | (E_PLANE if pn else 0)
        ap, cl = _g(e, "antipad"), _g(e, "clearance")
        ap = -1.0 if ap is None else -2.0 if ap == "class" else float(ap)
        out += _PLNE_ENT.pack(_g(e, "layer"), pn, ef, _u32(_g(e, "neck_lo2", 0)),
                              float(_g(e, "link_max", 0.0)),
                              float(_g(e, "min_neck", 0.0)), -1.0 if cl is None else float(cl),
                              ap, _g(e, "link_r2", 0), _g(e, "neck_hi2", 0))
        if ef & E_PLANE:
            ct, cv, pm = list(_g(e, "cut_track")), list(_g(e, "cut_via")), list(_g(e, "pad_margin"))
            if not len(ct) == len(cv) == len(pm) == nk:
                raise ValueError("PLNE: cut_track / cut_via / pad_margin are not nkind long")
            out += le_array("i", ct + cv)
            _align8(out)
            out += struct.pack("<%dd" % nk, *pm)
            out += bytes(_g(e, "outline"))
            out += b"\0" * (-len(out) % 8)
        if ef & E_LINKS:
            out += bytes(area)
            out += b"\0" * (-len(out) % 8)
    return bytes(out)


def _pack_fixd(f):
    """FIXD (18.15): net, kind (0 / 1 or "segment" / "via"), layer (None: -1), cls (None: -1),
    piece, x0, y0, x1, y1, width, drill (None: 0)."""
    kind = _g(f, "kind")
    if isinstance(kind, str):
        kind = FIXD_KINDS.index(kind)
    layer, cls, drill = _g(f, "layer"), _g(f, "cls"), _g(f, "drill")
    return _FIXD.pack(_g(f, "net"), _u32(kind), -1 if layer is None else layer,
                      -1 if cls is None else cls, _u32(_g(f, "piece")), 0,
                      *(float(_g(f, k)) for k in ("x0", "y0", "x1", "y1", "width")),
                      0.0 if drill is None else float(drill))


def _pack_rsrv(f):
    """RSRV (18.16): rid, net, kind (0 / 1 or "cells" / "area"), rflags, layers (a mask), rad
    (kind 0), box (i0, j0, i1, j1; kind 1), area (x0, y0, x1, y1 mm; kind 1), cells, anchors,
    cov (encoded cells)."""
    kind = _g(f, "kind")
    if isinstance(kind, str):
        kind = RSRV_KINDS.index(kind)
    rad = list(_g(f, "rad", None) or ())
    cells, anchors, cov = (list(_g(f, k, None) or ()) for k in ("cells", "anchors", "cov"))
    box = _g(f, "box", None) or (0, 0, 0, 0)
    area = _g(f, "area", None) or (0.0, 0.0, 0.0, 0.0)
    out = bytearray(_RSRV.pack(_g(f, "rid"), _g(f, "net"), _u32(kind), _u32(_g(f, "rflags", 0)),
                               _u32(_g(f, "layers", 0)), len(rad), *(int(v) for v in box),
                               len(cells), len(anchors), len(cov), 0,
                               *(float(v) for v in area)))
    out += le_array("i", rad)
    for x in (cells, anchors, cov):
        out += le_array("I", x)
    return bytes(out)


def _pack_rlse(f):
    return _RLSE.pack(_g(f, "rid"), _g(f, "net"))


def _pack_bvia(f):
    """BVIA (18.17): net (BLOCK: none), nplanes, box (i0, j0, i1, j1), x0, y0, x1, y1 (mm)."""
    return _BVIA.pack(_g(f, "net"), _u32(_g(f, "nplanes")), *(int(v) for v in _g(f, "box")),
                      *(float(_g(f, k)) for k in ("x0", "y0", "x1", "y1")))


_PACKERS2 = {"RUN ": _pack_run2, "GRDS": _pack_grds2, "SRCH": _pack_srch2,    # 2.0 layouts
             "NSET": _pack_nset, "LOCK": _pack_lock, "CLSS": _pack_clss,        # 2.0 only
             "PLNE": _pack_plne, "FIXD": _pack_fixd, "RSRV": _pack_rsrv,
             "RLSE": _pack_rlse, "BVIA": _pack_bvia}


# -- writer ---------------------------------------------------------------------
class TraceWriter:
    """File header plus chunks.  Each chunk is built in memory (header, payload,
    padding) and written with one write() and one flush() (spec 3.3).  major: the
    version in the header, 1 (default) or 2; the caller packs payloads for it."""

    def __init__(self, path, open_time=None, major=MAJOR):
        if major not in MAJORS:
            raise ValueError("trace format major version %r: only %s" % (major, MAJORS))
        self.path = path
        self.major = major
        self.f = open(path, "wb")
        self.open_time = time.time() if open_time is None else float(open_time)
        self._t0 = time.perf_counter()
        self._last_t = 0.0
        self.f.write(HEADER.pack(MAGIC, major, MINOR, 0, self.open_time))
        self.f.flush()
        self.offset = HEADER.size           # file offset of the next chunk

    def now(self):
        return time.perf_counter() - self._t0

    def chunk(self, tag, payload, t=None):
        """Write one chunk; returns its file offset.  t defaults to now and is
        never smaller than the previous chunk's t."""
        if isinstance(tag, str):
            tag = tag.encode("ascii")
        if len(tag) != 4 or any(b < 0x20 or b > 0x7E for b in tag):
            raise ValueError("bad chunk tag %r" % tag)
        n = len(payload)
        if n > 0xFFFFFFFF:
            raise ValueError("chunk payload too large (%d bytes)" % n)
        t = self.now() if t is None else float(t)
        t = max(t, self._last_t)
        self._last_t = t
        data = b"".join((CHUNK.pack(tag, n, t), payload, b"\0" * (-n % 8)))
        off = self.offset
        self.f.write(data)
        self.f.flush()
        self.offset += len(data)
        return off

    def close(self):
        if self.f is not None:
            self.f.close()
            self.f = None


# -- BRD ----------------------------------------------------------------------
class BoardWriter:
    """Builds a ``BRD `` payload (spec 7.18).  All coordinates are board nm
    (ints), angles degrees.  Layers are referred to by the index returned by
    layer(), footprints by the index returned by footprint().

        bw = BoardWriter("placed", thickness_mm=1.6, origin_nm=(ox, oy))
        f_cu = bw.layer("F.Cu", 0, 0)
        bw.net(1, "GND")
        fp = bw.footprint("U1", "MCU", "Lib:QFN", x, y)
        bw.polyset(f_cu, [[[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]]], net=1, fp=fp, role=0)
        rec.board(bw)       # or tracefile.pack("BRD ", bw)
    """

    def __init__(self, label, thickness_mm=1.6, origin_nm=(0, 0)):
        self.label = label
        self.thickness_mm = float(thickness_mm)
        self.origin_x_nm, self.origin_y_nm = int(origin_nm[0]), int(origin_nm[1])
        self.layers = []            # (kicad_id, type, name)
        self.stackup = []           # (thickness_mm, er or NaN, name)
        self.nets = []              # (code, name)
        self.footprints = []        # (rot_deg, x, y, flipped, ref, value, fpid)
        self.records = []           # SimpleNamespace(kind=..., fields of the kind)

    @classmethod
    def from_fields(cls, f):
        bw = cls(_g(f, "label"), _g(f, "thickness_mm"), (_g(f, "origin_x_nm"), _g(f, "origin_y_nm")))
        bw.layers = [tuple(x) for x in _g(f, "layers")]
        bw.stackup = [tuple(x) for x in _g(f, "stackup")]
        bw.nets = [tuple(x) for x in _g(f, "nets")]
        bw.footprints = [tuple(x) for x in _g(f, "footprints")]
        bw.records = list(_g(f, "records"))
        return bw

    def layer(self, name, kicad_id=-1, type=-1):
        self.layers.append((int(kicad_id), int(type), name))
        return len(self.layers) - 1

    def layer_index(self, name):
        for k, (_, _, n) in enumerate(self.layers):
            if n == name:
                return k
        raise KeyError(name)

    def stackup_item(self, name, thickness_mm, er=None):
        self.stackup.append((float(thickness_mm), float("nan") if er is None else float(er), name))

    def net(self, code, name):
        self.nets.append((int(code), name))

    def footprint(self, ref, value, fpid, x, y, rot_deg=0.0, flipped=False):
        self.footprints.append((float(rot_deg), int(x), int(y), 1 if flipped else 0, ref, value, fpid))
        return len(self.footprints) - 1

    def polyset(self, layer_index, polys, net=-1, fp=-1, role=ROLE_GRAPHIC, sub=0):
        """polys: [polygon], polygon = [contour], contour = [(x, y)] (first contour the
        outline, the rest holes).  sub = 0 filled (even-odd), > 0 stroked with that width."""
        polys = [[[(int(x), int(y)) for x, y in c] for c in poly] for poly in polys]
        self.records.append(SimpleNamespace(kind=POLYSET, layer_index=int(layer_index), net=int(net),
                                            fp=int(fp), role=int(role), sub=int(sub), polys=polys))

    def hole(self, x, y, w, h=None, rot_deg=0.0, plated=True, shape=0, fp=-1, net=-1):
        self.records.append(SimpleNamespace(kind=HOLE, x=int(x), y=int(y), w=int(w),
                                            h=int(w if h is None else h), rot_deg=float(rot_deg),
                                            plated=1 if plated else 0, shape=int(shape), fp=int(fp),
                                            net=int(net)))

    def padinfo(self, fp, net, x, y, attrib, number):
        self.records.append(SimpleNamespace(kind=PADINFO, fp=int(fp), net=int(net), x=int(x),
                                            y=int(y), attrib=int(attrib), number=number))

    def track(self, layer_index, net, x0, y0, x1, y1, w):
        self.records.append(SimpleNamespace(kind=TRACK, layer_index=int(layer_index), net=int(net),
                                            x0=int(x0), y0=int(y0), x1=int(x1), y1=int(y1), w=int(w)))

    def via(self, x, y, dia, drill, net, top_layer_index, bottom_layer_index):
        self.records.append(SimpleNamespace(kind=VIA, x=int(x), y=int(y), dia=int(dia),
                                            drill=int(drill), net=int(net),
                                            top_layer_index=int(top_layer_index),
                                            bottom_layer_index=int(bottom_layer_index)))

    def text(self, layer_index, fp, x, y, angle_deg, text):
        self.records.append(SimpleNamespace(kind=TEXT, layer_index=int(layer_index), fp=int(fp),
                                            x=int(x), y=int(y), angle_deg=float(angle_deg), text=text))

    def raw_record(self, kind, body):
        """A record of a kind this version does not know (for tests of skipping).  The body
        is stored zero-padded to a multiple of 8, as a reader gives it back."""
        self.records.append(SimpleNamespace(kind=int(kind), raw=_pad8(bytes(body))))

    @staticmethod
    def _body(r):
        k = r.kind
        if k == POLYSET:
            b = bytearray(_POLY.pack(r.layer_index, r.net, r.fp, r.role, r.sub, len(r.polys)))
            for poly in r.polys:
                b += struct.pack("<I", len(poly))
                for c in poly:
                    b += struct.pack("<I", len(c))
                    b += le_array("i", [v for xy in c for v in xy])
            return bytes(b)
        if k == HOLE:
            return _HOLE.pack(r.x, r.y, r.w, r.h, r.rot_deg, r.plated, r.shape, r.fp, r.net)
        if k == PADINFO:
            return _PADINFO.pack(r.fp, r.net, r.x, r.y, r.attrib) + pack_str(r.number)
        if k == TRACK:
            return _7I.pack(r.layer_index, r.net, r.x0, r.y0, r.x1, r.y1, r.w)
        if k == VIA:
            return _7I.pack(r.x, r.y, r.dia, r.drill, r.net, r.top_layer_index, r.bottom_layer_index)
        if k == TEXT:
            return _TEXT.pack(r.layer_index, r.fp, r.x, r.y, r.angle_deg) + pack_str(r.text)
        return r.raw

    def payload(self):
        b = bytearray(_BRD.pack(self.thickness_mm, self.origin_x_nm, self.origin_y_nm))
        b += pack_str(self.label)
        b += struct.pack("<I", len(self.layers))
        for kid, typ, name in self.layers:
            b += struct.pack("<ii", kid, typ) + pack_str(name)
        b += struct.pack("<I", len(self.stackup))
        for th, er, name in self.stackup:
            _align8(b)
            b += struct.pack("<dd", th, er) + pack_str(name)
        b += struct.pack("<I", len(self.nets))
        for code, name in self.nets:
            b += struct.pack("<i", code) + pack_str(name)
        b += struct.pack("<I", len(self.footprints))
        for rot, x, y, flipped, ref, value, fpid in self.footprints:
            _align8(b)
            b += _FP.pack(rot, x, y, flipped, 0) + pack_str(ref) + pack_str(value) + pack_str(fpid)
        b += struct.pack("<I", len(self.records))
        _align8(b)
        for r in self.records:
            body = _pad8(self._body(r))
            b += struct.pack("<II", r.kind, len(body)) + body
        return bytes(b)


# -- reader ---------------------------------------------------------------------
class _Cur:
    """Bounds-checked little-endian cursor over one payload."""
    __slots__ = ("b", "o", "n")

    def __init__(self, b):
        self.b, self.o, self.n = b, 0, len(b)

    def need(self, k):
        if k < 0 or self.o + k > self.n:
            raise CorruptChunk("payload too short: need %d bytes at offset %d, length %d"
                               % (k, self.o, self.n))

    def st(self, s):
        self.need(s.size)
        v = s.unpack_from(self.b, self.o)
        self.o += s.size
        return v

    def u32(self):
        self.need(4)
        v = struct.unpack_from("<I", self.b, self.o)[0]
        self.o += 4
        return v

    def i32(self):
        self.need(4)
        v = struct.unpack_from("<i", self.b, self.o)[0]
        self.o += 4
        return v

    def raw(self, k):
        self.need(k)
        v = bytes(self.b[self.o:self.o + k])
        self.o += k
        return v

    def arr(self, typecode, count):
        size = array.array(typecode).itemsize
        return _from_le(typecode, self.raw(count * size))

    def str(self):
        n = self.u32()
        b = self.raw((n + 3) & ~3)
        return b[:n].decode("utf-8", errors="replace")

    def align8(self):
        if self.o & 7:
            self.o += 4


def _parse_run(c, ctx):
    v = c.st(_RUN)
    f = SimpleNamespace(
        nx=v[0], ny=v[1], nd=v[2], block=v[3], via_cost=v[4], rip_cost=v[5], max_rips=v[6],
        h_max=v[7], h_min=v[8], h_off=v[9], r_track=[v[10], v[11]], r_wide=[v[12], v[13]],
        r_via=[v[14], v[15]], r_via_space=v[16], flags=v[17], cell=v[18], origin_x=v[19],
        origin_y=v[20], track=v[21], track_wide=v[22], pad_clear=[v[23], v[24]], pad_novia=v[25],
        edge_margin=[v[26], v[27]], via_dia=v[28], via_drill=v[29])
    if not (0 < f.nx <= MAX_SIDE and 0 < f.ny <= MAX_SIDE):
        raise CorruptChunk("RUN: grid %d x %d; nx and ny must be 1 to %d (the router's limit)"
                           % (f.nx, f.ny, MAX_SIDE))
    nd = f.nd
    if nd < 0 or nd > 4096:
        raise CorruptChunk("RUN: nd = %d" % nd)
    d = c.arr("i", 3 * nd)
    f.dirs = [(d[3 * k], d[3 * k + 1], d[3 * k + 2]) for k in range(nd)]
    s = c.arr("i", 2 * nd)
    f.step = [list(s[:nd]), list(s[nd:])]
    t = c.arr("i", (nd + 1) * nd)
    f.turn = [list(t[k * nd:(k + 1) * nd]) for k in range(nd + 1)]
    f.producer = c.str()
    f.layer_name = [c.str(), c.str()]
    f.nl = f.nlev = 2
    return f


def _parse_run2(c, ctx):
    v = c.st(_RUN2)
    f = SimpleNamespace(
        nx=v[0], ny=v[1], nd=v[2], block=v[3], via_cost=v[4], rip_cost=v[5], max_rips=v[6],
        h_max=v[7], h_min=v[8], h_off=v[9], r_track=[v[10], v[11]], r_wide=[v[12], v[13]],
        r_via=[v[14], v[15]], r_via_space=v[16], flags=v[17], cell=v[18], origin_x=v[19],
        origin_y=v[20], track=v[21], track_wide=v[22], pad_clear=[v[23], v[24]], pad_novia=v[25],
        edge_margin=[v[26], v[27]], via_dia=v[28], via_drill=v[29], nl=v[30], nlev=v[31])
    if not (0 < f.nx <= MAX_SIDE and 0 < f.ny <= MAX_SIDE):
        raise CorruptChunk("RUN: grid %d x %d; nx and ny must be 1 to %d (the router's limit)"
                           % (f.nx, f.ny, MAX_SIDE))
    if not (2 <= f.nl <= MAX_LAYERS and 2 <= f.nlev <= MAX_LEVELS):
        raise CorruptChunk("RUN: nl = %d, nlev = %d; each must be 2 to %d (spec 18.6)"
                           % (f.nl, f.nlev, MAX_LAYERS))
    nd, nl = f.nd, f.nl
    if nd < 0 or nd > 4096:
        raise CorruptChunk("RUN: nd = %d" % nd)
    d = c.arr("i", 3 * nd)
    f.dirs = [(d[3 * k], d[3 * k + 1], d[3 * k + 2]) for k in range(nd)]
    s = c.arr("i", nl * nd)
    f.step = [list(s[k * nd:(k + 1) * nd]) for k in range(nl)]
    t = c.arr("i", (nd + 1) * nd)
    f.turn = [list(t[k * nd:(k + 1) * nd]) for k in range(nd + 1)]
    lc = c.arr("i", nl * nl)
    f.layer_cost = [list(lc[k * nl:(k + 1) * nl]) for k in range(nl)]
    f.layer_mode = list(c.arr("I", nl))
    if any(m >= len(LAYER_MODES) for m in f.layer_mode):
        raise CorruptChunk("RUN: layer_mode %r; each must be 0 to 2" % (f.layer_mode,))
    f.producer = c.str()
    f.layer_name = [c.str() for _ in range(nl)]
    return f


def _parse_nets(c, ctx):
    n = c.u32()
    entries = []
    for _ in range(n):
        code = c.i32()
        entries.append((code, c.str()))
    return SimpleNamespace(entries=entries)


def _parse_pad(c, ctx):
    v = c.st(_PAD)
    f = SimpleNamespace(**dict(zip(("net", "layers", "power", "cx", "cy", "x0", "y0", "x1", "y1",
                                    "d_t", "d_w", "d_novia"), v)))
    f.pflags, f.cls = 0, None
    if ctx.get("major") == 2 and c.n - c.o >= _PAD_EXT.size:   # 18.13
        f.pflags, cls = c.st(_PAD_EXT)
        f.cls = None if cls < 0 else cls
    return f


def _parse_rect(c, ctx):
    v = c.st(_RECT)
    return SimpleNamespace(**dict(zip(("op", "net", "layers", "levels", "x0", "y0", "x1", "y1",
                                       "d_t", "d_w"), v)))


def _parse_disc(c, ctx):
    v = c.st(_DISC)
    return SimpleNamespace(**dict(zip(("net", "layer", "i", "j", "r_t", "r_w"), v)))


def _parse_via(c, ctx):
    v = c.st(_VIA)
    f = SimpleNamespace(**dict(zip(("copper_id", "net", "i", "j", "power", "added", "ctx",
                                    "route_id"), v)))
    f.cls = None
    if ctx.get("major") == 2 and c.n - c.o >= _VIA_CLS.size:   # 18.13
        f.cls = c.st(_VIA_CLS)[0]
    return f


def _parse_snap(c, ctx):
    c.need(4)
    return SimpleNamespace()


def _parse_grds(c, ctx):
    which, nc = c.u32(), c.u32()
    label = c.str()
    if ctx.get("nc") is not None and nc != ctx["nc"]:
        raise CorruptChunk("GRDS: nc = %d, current RUN has %d" % (nc, ctx["nc"]))
    f = SimpleNamespace(which=which, nc=nc, label=label)
    for k in ("T0", "T1", "W0", "W1"):
        setattr(f, k, c.arr("i", nc))
    f.novia = c.raw(nc)
    return f


def _parse_grds2(c, ctx):
    which, nc, nl, nlev = c.st(_GRDS2)
    label = c.str()
    for name, got in (("nc", nc), ("nl", nl), ("nlev", nlev)):
        if ctx.get(name) is not None and got != ctx[name]:
            raise CorruptChunk("GRDS: %s = %d, current RUN has %d" % (name, got, ctx[name]))
    if not (2 <= nl <= MAX_LAYERS and 2 <= nlev <= MAX_LEVELS):
        raise CorruptChunk("GRDS: nl = %d, nlev = %d" % (nl, nlev))
    c.need((4 * nl * nlev + 1) * nc)
    f = SimpleNamespace(which=which, nc=nc, nl=nl, nlev=nlev, label=label)
    f.grids = [c.arr("i", nc) for _ in range(nl * nlev)]
    f.novia = c.raw(nc)
    f.planes = []                           # class sessions: planes 1.. (18.13)
    while nc and c.n - c.o >= nc and len(f.planes) < MAX_PLANES - 1:
        f.planes.append(c.raw(nc))
    return f


def _parse_rnb(c, ctx):
    rid, net, wide, power, npads, _ = c.st(_RNB)
    c.need(npads * _RNB_PAD.size)
    pads = [c.st(_RNB_PAD) for _ in range(npads)]
    name = c.str()
    labels = [c.str() for _ in range(npads)]
    return SimpleNamespace(route_id=rid, net=net, wide=wide, power=power, pads=pads, name=name,
                           labels=labels)


def _parse_rne(c, ctx):
    rid, net, rips_after, nripped, nfailed, status = c.st(_RNE)
    c.need(4 * (nripped + nfailed))
    ripped = [c.str() for _ in range(nripped)]
    failed = [c.str() for _ in range(nfailed)]
    return SimpleNamespace(route_id=rid, net=net, rips_after=rips_after, status=status,
                           ripped=ripped, failed=failed)


_SRCH_NAMES = ("search_id", "route_id", "ctx", "net", "flags", "gi", "gj", "rips_at_call",
               "max_cost", "cost", "expanded", "duration_s", "nsrc", "ntgt", "npath", "ntrace",
               "ntrace_total", "repeat_of", "enc", "reserved")


def _parse_srch(c, ctx):
    f = SimpleNamespace(**dict(zip(_SRCH_NAMES, c.st(_SRCH))))
    del f.reserved
    f.src = c.arr("I", f.nsrc)
    f.tgt = c.arr("I", f.ntgt)
    f.path = c.arr("I", f.npath)
    if f.enc == 0:
        f.trace_cell = c.arr("I", f.ntrace)
        f.trace_d = c.arr("i", f.ntrace) if f.flags & S_HAS_COSTS else array.array("i")
        f.trace_raw = None
    else:                                   # unknown encoding: no wavefront (7.11)
        f.trace_cell, f.trace_d = array.array("I"), array.array("i")
        f.trace_raw = bytes(c.b[c.o:])
    return f


_SRCH2_NAMES = _SRCH_NAMES[:-1] + ("fixed_len", "level", "via_level", "layer_mask", "via_cost",
                                   "max_expand", "nban", "status", "qflags", "via_plane")


def _parse_srch2(c, ctx):
    f = SimpleNamespace(**dict(zip(_SRCH2_NAMES, c.st(_SRCH2))))
    if f.fixed_len < _SRCH2.size or f.fixed_len & 7:
        raise CorruptChunk("SRCH: fixed_len = %d (at least %d, a multiple of 8)"
                           % (f.fixed_len, _SRCH2.size))
    c.need(f.fixed_len - _SRCH2.size)
    f.links_mask, f.nseed, f.nvban = None, 0, 0
    if f.fixed_len >= SRCH_LINKS_LEN:       # PLNE sessions (18.14)
        f.links_mask, f.nseed, f.nvban, _ = c.st(_SRCH_LINKS)
    c.o = f.fixed_len                       # fields of a later 2.x minor are skipped
    f.src = c.arr("I", f.nsrc)
    f.tgt = c.arr("I", f.ntgt)
    f.ban = c.arr("I", f.nban)
    f.vban = c.arr("I", f.nvban)
    f.seed = c.arr("I", f.nseed)
    f.path = c.arr("I", f.npath)
    if f.enc == 0:
        f.trace_cell = c.arr("I", f.ntrace)
        f.trace_d = c.arr("i", f.ntrace) if f.flags & S_HAS_COSTS else array.array("i")
        f.trace_raw = None
    else:                                   # unknown encoding: no wavefront (7.11)
        f.trace_cell, f.trace_d = array.array("I"), array.array("i")
        f.trace_raw = bytes(c.b[c.o:])
    return f


def _parse_cmit(c, ctx):
    v = c.st(_CMIT)
    f = SimpleNamespace(copper_id=v[0], net=v[1], flags=v[2], power=v[3], ctx=v[4], route_id=v[5],
                        width_mm=v[10], cls=v[9])     # cls: class index + 1, 0 none (18.13)
    npath, nstub, nvia = v[6], v[7], v[8]
    c.need(nstub * _STUB.size + nvia * 8 + npath * 4)
    f.stubs = []
    for _ in range(nstub):
        layer, _, x0, y0, x1, y1, w = c.st(_STUB)
        f.stubs.append((layer, x0, y0, x1, y1, w))
    f.vias = [c.st(_IJ) for _ in range(nvia)]
    f.path = c.arr("I", npath)
    return f


def _parse_rbld(c, ctx):
    rid, n = c.u32(), c.u32()
    c.need(8 * n)
    nets = list(c.arr("i", n))
    names = [c.str() for _ in range(n)]
    return SimpleNamespace(route_id=rid, nets=nets, names=names)


def _parse_rip(c, ctx):
    net, cx, rid, n = c.st(_RIP)
    removed = list(c.arr("I", n))
    return SimpleNamespace(net=net, ctx=cx, route_id=rid, removed=removed)


def _parse_drop(c, ctx):
    net, ok, mc = c.st(_DROP)
    return SimpleNamespace(net=net, ok=ok, max_cost=mc, name=c.str(), pad_label=c.str())


def _parse_mark(c, ctx):
    level = c.u32()
    return SimpleNamespace(level=level, text=c.str())


def _parse_rout(c, ctx):
    nseg, nvia = c.u32(), c.u32()
    c.need(nseg * _ROUT_SEG.size + nvia * _ROUT_VIA.size)
    segs = [c.st(_ROUT_SEG) for _ in range(nseg)]
    vias = [c.st(_ROUT_VIA)[:3] for _ in range(nvia)]
    return SimpleNamespace(segs=segs, vias=vias)


def _parse_end(c, ctx):
    v = c.st(_END)
    f = SimpleNamespace(searches=v[0], routes=v[1], nfailed=v[2], rips=v[3], expanded_total=v[4],
                        trace_entries=v[5], wall_s=v[6])
    c.need(8 * f.nfailed)
    f.failed = []
    for _ in range(f.nfailed):
        name = c.str()
        f.failed.append((name, c.str()))
    return f


def _parse_record(kind, body):
    c = _Cur(body)
    if kind == POLYSET:
        li, net, fp, role, sub, npoly = c.st(_POLY)
        c.need(4 * npoly)
        polys = []
        for _ in range(npoly):
            ncont = c.u32()
            c.need(4 * ncont)
            poly = []
            for _ in range(ncont):
                npts = c.u32()
                xy = c.arr("i", 2 * npts)
                poly.append([(xy[2 * k], xy[2 * k + 1]) for k in range(npts)])
            polys.append(poly)
        return SimpleNamespace(kind=kind, layer_index=li, net=net, fp=fp, role=role, sub=sub,
                               polys=polys)
    if kind == HOLE:
        v = c.st(_HOLE)
        return SimpleNamespace(kind=kind, **dict(zip(("x", "y", "w", "h", "rot_deg", "plated",
                                                      "shape", "fp", "net"), v)))
    if kind == PADINFO:
        v = c.st(_PADINFO)
        return SimpleNamespace(kind=kind, fp=v[0], net=v[1], x=v[2], y=v[3], attrib=v[4],
                               number=c.str())
    if kind == TRACK:
        v = c.st(_7I)
        return SimpleNamespace(kind=kind, **dict(zip(("layer_index", "net", "x0", "y0", "x1", "y1",
                                                      "w"), v)))
    if kind == VIA:
        v = c.st(_7I)
        return SimpleNamespace(kind=kind, **dict(zip(("x", "y", "dia", "drill", "net",
                                                      "top_layer_index", "bottom_layer_index"), v)))
    if kind == TEXT:
        v = c.st(_TEXT)
        return SimpleNamespace(kind=kind, layer_index=v[0], fp=v[1], x=v[2], y=v[3], angle_deg=v[4],
                               text=c.str())
    return SimpleNamespace(kind=kind, raw=bytes(body))


def _parse_brd(c, ctx):
    th, ox, oy = c.st(_BRD)
    f = SimpleNamespace(thickness_mm=th, origin_x_nm=ox, origin_y_nm=oy, label=c.str())
    n = c.u32()
    c.need(12 * n)
    f.layers = []
    for _ in range(n):
        kid, typ = c.i32(), c.i32()
        f.layers.append((kid, typ, c.str()))
    n = c.u32()
    c.need(20 * n)
    f.stackup = []
    for _ in range(n):
        c.align8()
        th_k, er = c.st(struct.Struct("<dd"))
        f.stackup.append((th_k, er, c.str()))
    n = c.u32()
    c.need(8 * n)
    f.nets = []
    for _ in range(n):
        code = c.i32()
        f.nets.append((code, c.str()))
    n = c.u32()
    c.need(36 * n)
    f.footprints = []
    for _ in range(n):
        c.align8()
        rot, x, y, flipped, _ = c.st(_FP)
        ref, value, fpid = c.str(), c.str(), c.str()
        f.footprints.append((rot, x, y, flipped, ref, value, fpid))
    n = c.u32()
    c.align8()
    c.need(8 * n)
    f.records = []
    for _ in range(n):
        kind, nbytes = c.u32(), c.u32()
        body = c.raw(nbytes)
        f.records.append(_parse_record(kind, body))
    return f


_PARSERS = {"RUN ": _parse_run, "NETS": _parse_nets, "PAD ": _parse_pad, "RECT": _parse_rect,
            "DISC": _parse_disc, "VIA ": _parse_via, "SNAP": _parse_snap, "GRDS": _parse_grds,
            "RNB ": _parse_rnb, "RNE ": _parse_rne, "SRCH": _parse_srch, "CMIT": _parse_cmit,
            "RBLD": _parse_rbld, "RIP ": _parse_rip, "DROP": _parse_drop, "MARK": _parse_mark,
            "ROUT": _parse_rout, "BRD ": _parse_brd, "END ": _parse_end}
def _parse_nset(c, ctx):
    net, nflags, via_cost, max_rips = c.st(_NSET)
    f = SimpleNamespace(net=net, nflags=nflags, via_cost=via_cost, max_rips=max_rips, cls=None)
    if c.n - c.o >= _NSET_CLS.size:         # class sessions (18.13)
        f.cls = c.st(_NSET_CLS)[0]
    return f


def _parse_clss(c, ctx):
    """CLSS (18.13) as a namespace like gridrouter.class_table()'s (levels without keys)."""
    ncl, nlev, npl, cflags, dflt, _, hc, hh, vpd, ec, pc = c.st(_CLSS)
    if ncl < 1 or not 2 <= nlev <= MAX_LEVELS or not 1 <= npl <= MAX_PLANES:
        raise CorruptChunk("CLSS: nclass = %d, nlev = %d, nplanes = %d" % (ncl, nlev, npl))
    if ctx.get("nlev") is not None and nlev != ctx["nlev"]:
        raise CorruptChunk("CLSS: nlev = %d, current RUN has %d" % (nlev, ctx["nlev"]))
    c.need(24 * npl + 8 * nlev + ncl * _CLSS_CLASS.size)
    planes, zone = [], []
    for _ in range(npl):
        dia, drill, z = struct.unpack_from("<3d", c.b, c.o)
        c.o += 24
        planes.append((dia, drill))
        zone.append(z)
    edge = list(c.arr("d", nlev))
    recs = []
    for _ in range(ncl):
        v = c.st(_CLSS_CLASS)
        pm = list(c.arr("d", nlev))
        rad = list(c.arr("i", 2 * nlev + npl))
        c.align8()
        recs.append((v, pm, rad))
    kinds = list(c.arr("I", nlev))
    names = [c.str() for _ in range(ncl)]
    if not 0 <= dflt < ncl:
        raise CorruptChunk("CLSS: default class %d of %d" % (dflt, ncl))
    cls = {}
    for n, (v, pm, rad) in zip(names, recs):
        fb, lev, vlev, plane = v[5:9]
        if not (-1 <= fb < ncl and 0 <= lev < nlev and 0 <= vlev < nlev and 0 <= plane < npl):
            raise CorruptChunk("CLSS: class %r: an index out of range" % (n,))
        cls[n] = dict(track=v[0], clearance=v[1], via_dia=v[2], drill=v[3], h_via=v[4],
                      fallback=None if fb < 0 else names[fb], level=lev, via_level=vlev,
                      plane=plane, pad_margin=pm, rad_track=rad[:nlev],
                      rad_via=rad[nlev:2 * nlev], rad_space=rad[2 * nlev:])
    rules = dict(hole_clearance=hc, hole_to_hole=hh, via_pad_dist=vpd,
                 edge_clearance=None if ec < 0 else ec, pad_clearance=None if pc < 0 else pc)
    return SimpleNamespace(names=names, default=names[dflt], cls=cls,
                           levels=[{"track": bool(k & 1), "via": bool(k & 2)} for k in kinds],
                           planes=planes, zone=zone, edge=None if ec < 0 else edge, rules=rules,
                           nlev=nlev, nplanes=npl, edge_safe=bool(cflags & C_EDGE_SAFE),
                           merge_levels=bool(cflags & C_MERGE_LEVELS))


def _parse_lock(c, ctx):
    net, op = c.st(_LOCK)
    return SimpleNamespace(net=net, op=op)


def _parse_plne(c, ctx):
    """PLNE (18.14): link_retries, nkind, entries (namespaces with the _pack_plne names;
    area / outline bytes or None, antipad None / "class" / mm, clearance None / mm)."""
    n, retries, nk, _ = c.st(_PLNE)
    nc = ctx.get("nc")
    if nc is None:
        raise CorruptChunk("PLNE: no RUN to give nc")
    if n > MAX_LAYERS or nk > 1 << 16:
        raise CorruptChunk("PLNE: nentry = %d, nkind = %d" % (n, nk))
    ents = []
    for _ in range(n):
        layer, pn, ef, lo2, lmax, neck_mm, cl, ap, r2, hi2 = c.st(_PLNE_ENT)
        if ef & ~(E_LINKS | E_PLANE) or not 0 <= layer < MAX_LAYERS:
            raise CorruptChunk("PLNE: an entry with layer %d, eflags %#x" % (layer, ef))
        e = SimpleNamespace(layer=layer, plane_net=pn, eflags=ef, link_max=lmax,
                            min_neck=neck_mm, clearance=None if cl < 0 else cl,
                            antipad=None if ap == -1 else "class" if ap == -2 else ap,
                            link_r2=r2, neck_lo2=lo2, neck_hi2=hi2, cut_track=None,
                            cut_via=None,
                            pad_margin=None, outline=None, area=None)
        if ef & E_PLANE:
            k = list(c.arr("i", 2 * nk))
            e.cut_track, e.cut_via = k[:nk], k[nk:]
            c.align8()
            e.pad_margin = list(c.arr("d", nk))
            e.outline = c.raw(nc)
            c.o += -c.o % 8
        if ef & E_LINKS:
            e.area = c.raw(nc)
            c.o += -c.o % 8
        ents.append(e)
    return SimpleNamespace(link_retries=retries, nkind=nk, entries=ents)


def _parse_fixd(c, ctx):
    net, kind, layer, cls, piece, _r, x0, y0, x1, y1, width, drill = c.st(_FIXD)
    return SimpleNamespace(net=net, kind=kind, layer=layer, cls=cls, piece=piece, x0=x0, y0=y0,
                           x1=x1, y1=y1, width=width, drill=drill)


def _parse_rsrv(c, ctx):
    (rid, net, kind, rflags, layers, nrad, i0, j0, i1, j1, ncell, nanchor, ncov, _r,
     x0, y0, x1, y1) = c.st(_RSRV)
    for k in (nrad, ncell, nanchor, ncov):
        c.need(4 * k)                       # before allocating: a corrupt count is caught
    rad = list(c.arr("i", nrad))
    cells, anchors, cov = (list(c.arr("I", k)) for k in (ncell, nanchor, ncov))
    return SimpleNamespace(rid=rid, net=net, kind=kind, rflags=rflags, layers=layers, rad=rad,
                           box=(i0, j0, i1, j1), area=(x0, y0, x1, y1), cells=cells,
                           anchors=anchors, cov=cov)


def _parse_rlse(c, ctx):
    rid, net = c.st(_RLSE)
    return SimpleNamespace(rid=rid, net=net)


def _parse_bvia(c, ctx):
    net, nplanes, i0, j0, i1, j1, x0, y0, x1, y1 = c.st(_BVIA)
    return SimpleNamespace(net=net, nplanes=nplanes, box=(i0, j0, i1, j1), x0=x0, y0=y0, x1=x1,
                           y1=y1)


_PARSERS2 = {"RUN ": _parse_run2, "GRDS": _parse_grds2, "SRCH": _parse_srch2,  # 2.0 layouts
             "NSET": _parse_nset, "LOCK": _parse_lock, "CLSS": _parse_clss,      # 2.0 only
             "PLNE": _parse_plne, "FIXD": _parse_fixd, "RSRV": _parse_rsrv,
             "RLSE": _parse_rlse, "BVIA": _parse_bvia}


def parse(tag, payload, nc=None, major=1, nl=None, nlev=None):
    """Fields of one chunk payload (bytes) as a SimpleNamespace, or None for an
    unknown tag.  Raises CorruptChunk if the payload is too short.  nc (and in
    2.0 nl, nlev): of the current RUN, checked against GRDS.  major: the file's
    version (RUN, GRDS and SRCH differ in 2.0)."""
    fn = (_PARSERS2.get(tag) if major == 2 else None) or _PARSERS.get(tag)
    if fn is None:
        return None
    return fn(_Cur(payload), {"nc": nc, "nl": nl, "nlev": nlev, "major": major})


class TraceReader:
    """Reads a trace file, or follows one while it is written (refresh()).

    Attributes: header (namespace or None while fewer than 24 bytes exist),
    chunks (list of namespaces: tag, t, offset, length, data, error),
    complete (an END was read), errors (corruption reports), off (file offset
    of the first chunk not read yet).  Unknown tags give data = None; a corrupt
    chunk gives data = None and error = the reason (it is skipped, spec 3.3).
    A complete chunk header with a non-printable tag stops reading for good."""

    def __init__(self, path=None, data=None):
        if (path is None) == (data is None):
            raise ValueError("give a path or data")
        self.path, self._data = path, data
        self.header = None
        self.chunks = []
        self.complete = False
        self.stopped = False
        self.errors = []
        self.off = 0
        self.size = 0
        self._nc = self._nl = self._nlev = None
        self.refresh()

    def _tail(self):
        if self._data is not None:
            self.size = len(self._data)
            return memoryview(self._data)[self.off:]
        with open(self.path, "rb") as f:
            f.seek(0, os.SEEK_END)
            self.size = f.tell()
            f.seek(self.off)
            return memoryview(f.read())

    def refresh(self):
        """Read chunks appended since the last call; returns how many were added."""
        if self.complete or self.stopped:
            return 0
        tail = self._tail()
        pos = 0
        if self.header is None:
            if len(tail) < HEADER.size:
                return 0                    # not written yet
            magic, major, minor, flags, open_time = HEADER.unpack_from(tail, 0)
            if magic != MAGIC:
                raise ValueError("not a gridrouter trace file (magic %r)" % bytes(magic))
            if major not in MAJORS:
                raise ValueError("unsupported trace format version %d.%d (this reader reads "
                                 "major %s)" % (major, minor, " and ".join(map(str, MAJORS))))
            self.header = SimpleNamespace(major=major, minor=minor, flags=flags,
                                          open_time=open_time)
            pos = HEADER.size
        added = 0
        n = len(tail)
        while True:
            if n - pos < CHUNK.size:
                break                       # tail not written yet
            tag_b, ln, t = CHUNK.unpack_from(tail, pos)
            if any(b < 0x20 or b > 0x7E for b in tag_b):
                self.errors.append("offset %d: non-printable chunk tag %r; file corrupt from here"
                                   % (self.off + pos, bytes(tag_b)))
                self.stopped = True
                break
            nxt = pos + CHUNK.size + ln + (-ln % 8)
            if nxt > n:
                break                       # chunk not completely written yet
            tag = tag_b.decode("ascii")
            ch = SimpleNamespace(tag=tag, t=t, offset=self.off + pos, length=ln, data=None,
                                 error=None)
            payload = bytes(tail[pos + CHUNK.size:pos + CHUNK.size + ln])
            try:
                ch.data = parse(tag, payload, self._nc, self.header.major, self._nl, self._nlev)
            except CorruptChunk as e:
                ch.error = str(e)
                self.errors.append("offset %d: %s chunk corrupt: %s" % (ch.offset, tag, e))
            if tag == "RUN ":
                # a corrupt RUN starts a session with no known grid (spec 6 rule 2)
                d = ch.data
                self._nc = None if d is None else d.nx * d.ny
                self._nl = None if d is None else d.nl
                self._nlev = None if d is None else d.nlev
            self.chunks.append(ch)
            added += 1
            pos = nxt
            if tag == "END ":
                self.complete = True
                break
        self.off += pos
        return added


def read_trace(source):
    """TraceReader of a path, or of bytes."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return TraceReader(data=bytes(source))
    return TraceReader(path=source)


# -- replay and checks -------------------------------------------------------------
class _Reservations:
    """The live reservations of one session (spec 18.16), kept by RSRV, RLSE and the changes
    of state CMIT, RIP and SNAP make, in file order."""

    def __init__(self):
        self.live = {}                      # rid -> namespace(net, used, anchors, cov)
        self.snapped = False                # the router has made a snapshot
        self.last = 0                       # the largest rid of the session

    def rsrv(self, d):
        if d.rflags & R_SNAPPED:
            self.snapped = True
        an = set(d.anchors)
        self.live[d.rid] = SimpleNamespace(net=d.net, used=bool(d.rflags & R_USED), anchors=an,
                                           cov=set(d.cov) & an)
        self.last = max(self.last, d.rid)

    def cmit(self, net, path):
        cells = None
        for rid in sorted(self.live):
            x = self.live[rid]
            if x.net != net or x.used or not x.anchors:
                continue
            if cells is None:
                cells = set(path)
            x.cov |= x.anchors & cells
            if x.cov == x.anchors:
                if self.snapped:
                    x.used = True
                else:
                    del self.live[rid]

    def rip(self, net):
        if self.snapped:
            for x in self.live.values():
                if x.net == net:
                    x.cov = set()
                    x.used = False

    def snap(self):
        self.snapped = True
        for rid in sorted(self.live):
            x = self.live[rid]
            if x.used:
                del self.live[rid]
            else:
                x.anchors -= x.cov
                x.cov = set()

    def state(self):
        return {rid: (x.net, "used" if x.used else "active")
                for rid, x in sorted(self.live.items())}


def replay(trace, upto=None):
    """Copper state (spec section 8) just after chunk index `upto` (default: the last).

    Returns a namespace: run (the latest RUN's fields, or None if there is no RUN or
    the latest one is corrupt), net_settings {net: (no_via, via_cost)} of the nets
    whose NSET settings (2.0, spec 18.11) differ from the defaults (False, -1),
    net_rips {net: max_rips} of the nets whose NSET has a rip budget (bit 3), locked,
    the set of nets locked there (2.0, spec 18.12: from LOCK op 1 to LOCK op 0, SNAP or
    RUN), classes (the session's CLSS, a namespace like gridrouter.class_table()'s,
    or None: 2.0, spec 18.13), net_class {net: (class name, allow_fallback)} of the nets
    whose NSET class or allow_fallback differs from the default class without fallback,
    planes (the session's PLNE or None: 2.0, spec 18.14), no_links (the set of nets set
    use_links=False there, NSET bit 2), fixed (the session's fixed copper, one tuple (kind,
    net, layer, x0, y0, x1, y1, width, drill) per FIXD in file order, as Router.fixed gives
    them: 2.0, spec 18.15), reservations ({rid: (net, state)} of the live reservations,
    state "active" or "used", as Router.reservations gives them: 2.0, spec 18.16), alive
    {copper_id: chunk}, edges {net: {layer: set of
    ((i,j),(i,j))}}, ewidth {(net, layer, edge): width}, vias {net: set of (i, j)},
    stubs {net: [(layer, x0, y0, x1, y1, w)]}.  edges / ewidth / stubs / vias are
    the union of the live copper items, applied in file order (a later CMIT's width
    wins on a shared edge); edges has an entry for each of the RUN's nl layers.  Every RUN, also a corrupt one, starts a new session
    with no copper; router chunks before the first RUN or after a corrupt RUN
    belong to no usable session and are ignored (spec 6 rules 2 and 3)."""
    chunks = trace.chunks if upto is None else trace.chunks[:upto + 1]
    run, alive, nsets, locked = None, {}, {}, set()
    classes, ncls, nrips = None, {}, {}
    planes, nolinks, fixed = None, set(), []
    res = _Reservations()
    for ch in chunks:
        if ch.tag == "RUN ":
            run, alive, nsets, locked = ch.data, {}, {}, set()
            classes, ncls, nrips = None, {}, {}
            planes, nolinks, fixed = None, set(), []
            res = _Reservations()
            continue
        d = ch.data
        if d is None or run is None:
            continue
        if ch.tag == "CLSS":
            classes = d
        elif ch.tag == "PLNE":
            planes = d
        elif ch.tag == "FIXD":
            via = d.kind == F_VIA
            fixed.append((FIXD_KINDS[d.kind] if d.kind < len(FIXD_KINDS) else d.kind, d.net,
                          None if via else d.layer, d.x0, d.y0, d.x1, d.y1, d.width,
                          d.drill if via else None))
        elif ch.tag == "LOCK":
            if d.op == L_LOCK:
                locked.add(d.net)
            elif d.op == L_UNLOCK:
                locked.discard(d.net)
        elif ch.tag == "SNAP":
            locked = set()
            res.snap()
        elif ch.tag == "RSRV":
            res.rsrv(d)
        elif ch.tag == "RLSE":
            res.live.pop(d.rid, None)
        elif ch.tag == "NSET":
            if d.nflags & N_NO_LINKS:
                nolinks.add(d.net)
            else:
                nolinks.discard(d.net)
            if d.nflags & N_NO_VIA == 0 and d.via_cost == -1:
                nsets.pop(d.net, None)
            else:
                nsets[d.net] = (bool(d.nflags & N_NO_VIA), d.via_cost)
            if d.nflags & N_MAX_RIPS:
                nrips[d.net] = d.max_rips
            else:
                nrips.pop(d.net, None)
            if classes is not None and d.cls is not None and 0 <= d.cls < len(classes.names):
                k, fb = classes.names[d.cls], bool(d.nflags & N_ALLOW_FALLBACK)
                if k == classes.default and not fb:
                    ncls.pop(d.net, None)
                else:
                    ncls[d.net] = (k, fb)
        elif ch.tag == "CMIT":
            alive[d.copper_id] = ch
            if res.live:
                res.cmit(d.net, d.path)
        elif ch.tag == "VIA " and d.added:
            alive[d.copper_id] = ch
        elif ch.tag == "RIP ":
            for cid in d.removed:
                alive.pop(cid, None)
            if res.live:
                res.rip(d.net)
    out = SimpleNamespace(run=run, alive=alive, edges={}, ewidth={}, vias={}, stubs={},
                          net_settings=nsets, net_rips=nrips, locked=locked, classes=classes,
                          net_class=ncls, planes=planes, no_links=nolinks, fixed=fixed,
                          reservations=res.state())
    if run is None:
        return out
    nx, nc = run.nx, run.nx * run.ny
    nl = getattr(run, "nl", 2)
    for cid in sorted(alive):
        ch = alive[cid]
        d = ch.data
        if ch.tag == "VIA ":
            out.vias.setdefault(d.net, set()).add((d.i, d.j))
            continue
        edges = out.edges.get(d.net)
        if edges is None:
            edges = out.edges[d.net] = {layer: set() for layer in range(nl)}
        path = [divmod(c, nc) for c in d.path]
        for k in range(1, len(path)):
            (pl, pidx), (layer, idx) = path[k - 1], path[k]
            if pl == layer:
                a, b = (pidx % nx, pidx // nx), (idx % nx, idx // nx)
                e = (min(a, b), max(a, b))
                edges.setdefault(layer, set()).add(e)
                out.ewidth[(d.net, layer, e)] = d.width_mm
        for ij in d.vias:
            out.vias.setdefault(d.net, set()).add(tuple(ij))
        if d.stubs:
            out.stubs.setdefault(d.net, []).extend(d.stubs)
    return out


_ROUTER_TAGS = frozenset(("PAD ", "RECT", "DISC", "VIA ", "SNAP", "GRDS", "RNB ", "RNE ", "SRCH",
                          "CMIT", "RBLD", "RIP ", "DROP", "ROUT", "NSET", "LOCK", "CLSS",
                          "PLNE", "FIXD", "RSRV", "RLSE", "BVIA"))


def check(trace, levels=False):
    """Checks a reader SHOULD make (spec 4.1, 6, 10), at the levels of spec 10.

    Errors: corrupt chunks, id mismatches, router chunks before the first RUN or
    in a session whose RUN is corrupt, cells out of range (3.4; nl * nc in 2.0,
    18.6), a CMIT stub layer >= nl, a GRDS whose nc is not the session's, a route_id that names no
    earlier RNB, a VIA with added = 0 and a copper id, and a RIP that lists a
    copper id that does not exist, belongs to an earlier session or was already
    removed.

    Warnings (inconsistencies that make no chunk corrupt): t decreasing or NaN,
    END not last, END counts and totals, SNAP not followed by GRDS which = 1,
    RNB / RNE pairing, route_id and ctx not matching the open route_net, other
    chunks inside a route_net, RBLD not followed by its RIPs, DROP not preceded
    by its SRCH / CMIT, repeat_of and other trace-field inconsistencies, a no_via
    SRCH (2.0) whose path changes layer or that ends at a new via, an NSET with
    via_cost < -1, an unknown nflags bit or a max_rips of 2^31 or more (or not 0 without
    bit 3), a LOCK (2.0) with an unknown op or a net
    outside 0 < net < BLOCK, an RNB, CMIT, VIA, DROP or RIP of a locked net and an RBLD
    whose nets name a locked net (spec 18.12), the PLNE checks of spec 18.14, a FIXD outside
    the bounds of spec 18.6 or whose piece id is not the next of the session (18.15), an RSRV,
    RLSE or BVIA outside the bounds of spec 18.6, an RSRV whose rid is not greater than every
    earlier one of the session or whose cov holds a cell that is not an anchor, an RLSE of a
    reservation that is not live or of another net (18.16, 18.17), a via
    cell outside the grid (VIA, CMIT vias; the via still takes its copper id),
    and a RIP removed list that is not strictly ascending or not exactly the
    copper of spec 7.14 (a listed copper id of another net of the session is
    still removed, as replay() does).

    Ids (4.1): a corrupt SRCH, RNB or CMIT takes the next id; after a mismatch
    the next expected id is the stored id plus one, so one gap is reported once.

    Returns a list of strings in file order, each warning prefixed with
    "warning: " (empty for a clean file).  With levels=True: a pair (errors,
    warnings) of lists of strings without the prefix."""
    out = []                                # (is_warning, text), file order

    def err(where, text):
        out.append((False, "%s: %s" % (where, text)))

    def warn(where, text):
        out.append((True, "%s: %s" % (where, text)))

    def route_ref(where, route_id):
        # a route_id names the open route_net, or NONE32 outside one (4.2, 6 rule 6)
        if route_id != NONE32 and route_id >= rid:
            err(where, "route_id %d names no earlier RNB" % route_id)
        elif route_id != (NONE32 if open_route is None else open_route):
            warn(where, "route_id %s, but the open route_net is %s" % (
                "-" if route_id == NONE32 else route_id, "-" if open_route is None else open_route))

    sid = rid = cid = 0                     # next expected ids (4.1)
    session = -1                            # index of the current session (each RUN starts one)
    run = None                              # its RUN; None before the first RUN or if corrupt
    nx = ny = nc = 0
    nl = 2                                  # layers of the session (RUN nl in 2.0)
    last_t = -math.inf
    open_route = None
    rnb_net = {}                            # route_id -> net of its RNB
    rne_seen = set()
    srch = {}                               # search_id -> data (this session)
    copper = {}                             # copper_id -> [session, net or None, removed]
    since_snap = {}                         # net -> its unremoved copper ids since SNAP / RUN
    snapped = False
    locked = set()                          # nets locked now (2.0, 18.12)
    clss = None                             # the session's CLSS (2.0, 18.13)
    plne = None                             # the session's PLNE (2.0, 18.14)
    lbits = 0                               # its links layers
    npiece = 0                              # FIXD pieces of the session (2.0, 18.15)
    res = _Reservations()                   # its reservations (2.0, 18.16)
    n_srch = n_rnb = 0
    exp_total = tr_total = 0
    chunks = trace.chunks
    for k, ch in enumerate(chunks):
        tag, d = ch.tag, ch.data
        where = "chunk %d (%s at %d)" % (k, tag, ch.offset)
        if math.isnan(ch.t):
            warn(where, "t is NaN")
        else:
            if ch.t < last_t:
                warn(where, "t decreases")
            last_t = ch.t
        if ch.error:
            err(where, ch.error)

        # -- ids: file-wide, never reset; a corrupt SRCH / RNB / CMIT takes its id too
        if tag == "SRCH":
            n_srch += 1
            if d is None:
                sid += 1
            else:
                if d.search_id != sid:
                    err(where, "search_id %d, expected %d" % (d.search_id, sid))
                sid = d.search_id + 1
        elif tag == "RNB ":
            n_rnb += 1
            if d is None:
                rid += 1
            else:
                if d.route_id != rid:
                    err(where, "route_id %d, expected %d" % (d.route_id, rid))
                rid = d.route_id + 1
        elif tag == "CMIT" or (tag == "VIA " and d is not None and d.added):
            this = cid if d is None else d.copper_id
            if this != cid:
                err(where, "copper_id %d, expected %d" % (this, cid))
            cid = this + 1
            copper[this] = [session, None if d is None else d.net, False]
        elif tag == "VIA " and d is not None and d.copper_id != NONE32:
            err(where, "VIA added = 0 with a copper id")

        # -- sessions (6 rules 2 and 3): every RUN starts one, also a corrupt RUN
        if tag == "RUN ":
            session += 1
            run = d
            nx, ny = (d.nx, d.ny) if d is not None else (0, 0)
            nc = nx * ny
            nl = getattr(d, "nl", 2)
            srch, since_snap, snapped, locked = {}, {}, False, set()
            clss = plne = None
            lbits = npiece = 0
            res = _Reservations()
            if open_route is not None:
                warn(where, "RUN while route_net %d has no RNE" % open_route)
                open_route = None
            continue
        if d is None:
            continue
        if tag in _ROUTER_TAGS:
            if session < 0:
                err(where, "before any RUN")
                continue
            if run is None:
                err(where, "in a router session whose RUN is corrupt")
                continue
        if open_route is not None and tag not in ("SRCH", "RBLD", "RIP ", "CMIT", "RNE "):
            warn(where, "inside route_net %d" % open_route)
        if locked and tag in ("RNB ", "CMIT", "VIA ", "DROP", "RIP ") and d.net in locked:
            warn(where, "%s of locked net %d" % (tag.strip(), d.net))

        if tag == "SRCH":
            if d.expanded >= 0:
                exp_total += d.expanded
            tr_total += d.ntrace
            # src / tgt may hold any value when the search raised (error, 3.4)
            names = ("path", "trace_cell") if d.flags & S_ERROR else \
                ("src", "tgt", "path", "trace_cell")
            if hasattr(d, "ban"):
                names += ("ban",)
            for name in names:
                a = getattr(d, name)
                if a and max(a) >= nl * nc:
                    err(where, "%s cell out of range" % name)
            for name in ("vban", "seed"):
                a = getattr(d, name, None)
                if a and max(a) >= nc:
                    warn(where, "%s cell out of range" % name)
            lm = getattr(d, "links_mask", None)
            if lm and lm & ~lbits:
                warn(where, "links_mask %#x has a layer without a links entry" % lm)
            if d.trace_cell and len(set(d.trace_cell)) != len(d.trace_cell):
                warn(where, "a trace cell appears twice")
            route_ref(where, d.route_id)
            if (d.ctx == 1) != (open_route is not None):
                warn(where, "ctx %d %s a route_net" % (d.ctx, "inside" if open_route is not None
                                                       else "outside"))
            if d.repeat_of != NONE32:
                t = srch.get(d.repeat_of)
                if t is None or t.repeat_of != NONE32:
                    warn(where, "repeat_of %d is not an earlier non-repeat search of the session"
                         % d.repeat_of)
                elif d.ntrace != 0 or d.ntrace_total != t.ntrace_total or \
                        (d.flags ^ t.flags) & (S_HAS_TRACE | S_HAS_COSTS):
                    warn(where, "repeat fields differ from search %d" % d.repeat_of)
            if d.ntrace > d.ntrace_total:
                warn(where, "ntrace > ntrace_total")
            if clss is not None and getattr(d, "via_plane", 0) >= clss.nplanes:
                warn(where, "via_plane %d outside the class table" % d.via_plane)
            if getattr(d, "qflags", 0) & Q_NO_VIA and nc:
                if d.flags & S_NEW_VIA or len({c // nc for c in d.path}) > 1:
                    warn(where, "a no_via search %s" % ("ends at a new via" if d.flags & S_NEW_VIA
                                                        else "changes layer"))
            srch[d.search_id] = d
        elif tag in ("CMIT", "VIA "):
            if clss is not None:
                k = d.cls - 1 if tag == "CMIT" else d.cls
                if k is None or not 0 <= k < len(clss.names):
                    warn(where, "class %r outside the class table" % (k,))
            if tag == "CMIT":
                if d.path and max(d.path) >= nl * nc:
                    err(where, "path cell out of range")
                if any(s[0] >= nl for s in d.stubs):
                    err(where, "stub layer %s" % ("> 1" if nl == 2 else ">= %d" % nl))
                out_of_grid = [v for v in d.vias if not (0 <= v[0] < nx and 0 <= v[1] < ny)]
                if out_of_grid:
                    warn(where, "via cell %r outside the grid" % (tuple(out_of_grid[0]),))
                if (d.ctx == 1) != (open_route is not None):
                    warn(where, "ctx %d %s a route_net" % (d.ctx, "inside" if open_route is not None
                                                           else "outside"))
            elif not (0 <= d.i < nx and 0 <= d.j < ny):
                warn(where, "via cell (%d, %d) outside the grid" % (d.i, d.j))
            if tag == "CMIT" or d.added:
                since_snap.setdefault(d.net, set()).add(d.copper_id)
            if tag == "CMIT" and res.live:
                res.cmit(d.net, d.path)
            route_ref(where, d.route_id)
        elif tag == "RNB ":
            if open_route is not None:
                warn(where, "route_net inside route_net %d" % open_route)
            open_route = d.route_id
            rnb_net[d.route_id] = d.net
        elif tag == "RNE ":
            if d.route_id >= rid:
                err(where, "route_id %d names no earlier RNB" % d.route_id)
            else:
                if open_route != d.route_id:
                    warn(where, "RNE without its RNB")
                if d.route_id in rne_seen:
                    warn(where, "second RNE for route_id %d" % d.route_id)
                if rnb_net.get(d.route_id, d.net) != d.net:
                    warn(where, "RNE net %d differs from its RNB's" % d.net)
                rne_seen.add(d.route_id)
            open_route = None
        elif tag == "SNAP":
            nxt = chunks[k + 1] if k + 1 < len(chunks) else None
            if nxt is not None and (nxt.tag != "GRDS" or nxt.data is None or nxt.data.which != 1):
                warn(where, "not followed by GRDS which = 1")
            since_snap, snapped, locked = {}, True, set()
            res.snap()
        elif tag == "GRDS":
            if d.nc != nc:
                err(where, "nc %d != %d" % (d.nc, nc))
        elif tag == "NSET":
            if d.via_cost < -1:
                warn(where, "via_cost %d < -1" % d.via_cost)
            known = N_NO_VIA | N_MAX_RIPS | (N_ALLOW_FALLBACK if clss is not None else 0) | \
                (N_NO_LINKS if lbits else 0)
            if d.nflags & ~known:
                warn(where, "unknown nflags bits %#x" % (d.nflags & ~known))
            if d.max_rips >= 1 << 31:
                warn(where, "max_rips %d >= 2^31" % d.max_rips)
            elif d.max_rips and not d.nflags & N_MAX_RIPS:
                warn(where, "max_rips %d without nflags bit 3" % d.max_rips)
            if clss is not None and (d.cls is None or not 0 <= d.cls < len(clss.names)):
                warn(where, "class %r outside the class table" % (d.cls,))
        elif tag == "CLSS":
            if clss is not None:
                warn(where, "a second CLSS in the session")
            clss = d
        elif tag == "PLNE":
            if plne is not None:
                warn(where, "a second PLNE in the session")
            plne = d
            nk = len(clss.names) if clss is not None else 2
            if d.nkind != nk:
                err(where, "nkind %d, the session has %d" % (d.nkind, nk))
            modes = getattr(run, "layer_mode", None) or []
            lbits = 0
            for e in d.entries:
                if not 0 <= e.layer < nl:
                    err(where, "entry layer %d outside the %d layers" % (e.layer, nl))
                    continue
                if e.eflags & E_LINKS:
                    lbits |= 1 << e.layer
                if e.layer < len(modes) and bool(e.eflags & E_LINKS) != (modes[e.layer] == 1):
                    warn(where, "layer %d: the links bit disagrees with the RUN layer mode"
                         % e.layer)
                if e.eflags & E_PLANE and not 0 < e.plane_net < BLOCK:
                    warn(where, "plane net %d outside 0 < net < BLOCK" % e.plane_net)
                if e.eflags & E_PLANE and (e.neck_hi2 < e.neck_lo2 or
                                           (e.neck_hi2 and not e.neck_lo2)):
                    warn(where, "layer %d: neck levels %d .. %d" % (e.layer, e.neck_lo2,
                                                                   e.neck_hi2))
        elif tag == "FIXD":
            if not 0 < d.net < BLOCK:
                warn(where, "net %d outside 0 < net < BLOCK" % d.net)
            if d.piece != npiece:
                warn(where, "piece %d, expected %d" % (d.piece, npiece))
            npiece += 1
            if d.kind == F_SEGMENT:
                if not 0 <= d.layer < nl:
                    warn(where, "segment layer %d outside the %d layers" % (d.layer, nl))
            elif d.kind == F_VIA:
                if d.layer != -1:
                    warn(where, "via layer %d, not -1" % d.layer)
                if not 0 < d.drill < d.width:
                    warn(where, "via drill %g outside 0 < drill < width %g" % (d.drill, d.width))
            else:
                warn(where, "unknown kind %d" % d.kind)
            if not d.width > 0:
                warn(where, "width %g is not > 0" % d.width)
            if d.cls != -1 and (clss is None or not 0 <= d.cls < len(clss.names)):
                warn(where, "class %d outside the class table" % d.cls)
        elif tag == "RSRV":
            if not 0 < d.net < BLOCK:
                warn(where, "net %d outside 0 < net < BLOCK" % d.net)
            if d.rid <= res.last:
                warn(where, "rid %d is not greater than %d" % (d.rid, res.last))
            if d.rflags & ~(R_USED | R_SNAPPED):
                warn(where, "unknown rflags bits %#x" % (d.rflags & ~(R_USED | R_SNAPPED)))
            nlev = getattr(run, "nlev", 2)
            if d.kind == 0:
                if len(d.rad) != nlev or any(not 0 <= v <= 255 for v in d.rad):
                    warn(where, "radii %r: %d radii from 0 to 255 expected" % (d.rad, nlev))
            elif d.kind == 1:
                i0, j0, i1, j1 = d.box
                if d.rad or d.layers >> nl or not (0 <= i0 <= i1 < nx and 0 <= j0 <= j1 < ny):
                    warn(where, "area layers %#x, box %r or radii outside the bounds"
                         % (d.layers, d.box))
            else:
                warn(where, "unknown kind %d" % d.kind)
            for name in ("cells", "anchors", "cov"):
                a = getattr(d, name)
                if a and max(a) >= nl * nc:
                    warn(where, "%s cell out of range" % name)
            if set(d.cov) - set(d.anchors):
                warn(where, "a cov cell is not an anchor")
            res.rsrv(d)
        elif tag == "RLSE":
            x = res.live.pop(d.rid, None)
            if x is None:
                warn(where, "reservation %d is not live" % d.rid)
            elif x.net != d.net:
                warn(where, "net %d, reservation %d is of net %d" % (d.net, d.rid, x.net))
        elif tag == "BVIA":
            if not (0 < d.net < BLOCK or d.net == BLOCK):
                warn(where, "net %d outside 0 < net <= BLOCK" % d.net)
            i0, j0, i1, j1 = d.box
            if not 1 <= d.nplanes <= MAX_PLANES or not (0 <= i0 <= i1 < nx and 0 <= j0 <= j1 < ny):
                warn(where, "nplanes %d or box %r outside the bounds" % (d.nplanes, d.box))
        elif tag == "LOCK":
            if not 0 < d.net < BLOCK:
                warn(where, "net %d outside 0 < net < BLOCK" % d.net)
            if d.op == L_LOCK:
                locked.add(d.net)
            elif d.op == L_UNLOCK:
                locked.discard(d.net)
            else:
                warn(where, "unknown op %d" % d.op)
        elif tag == "RBLD":
            bad = sorted({n for n in d.nets if n in locked})
            if bad:
                warn(where, "names locked net%s %s" % ("s" if len(bad) > 1 else "",
                                                       ", ".join(map(str, bad))))
            want = [n for n in d.nets if n != -1]
            got = []
            for c in chunks[k + 1:k + 1 + len(want)]:
                if c.tag != "RIP " or c.data is None or c.data.ctx != 1 or \
                        c.data.route_id != d.route_id:
                    break
                got.append(c.data.net)
            if got != want:
                warn(where, "followed by RIPs of %r, expected %r" % (got, want))
            route_ref(where, d.route_id)
        elif tag == "RIP ":
            removed = list(d.removed)
            if any(b <= a for a, b in zip(removed, removed[1:])):
                warn(where, "removed not strictly ascending")
            route_ref(where, d.route_id)
            # 7.14: exactly the net's unremoved copper of the session since its last
            # SNAP (since RUN if none); before the session's first SNAP an empty
            # list is also right (the router was never snapshotted).
            live = sorted(since_snap.get(d.net, ()))
            for x in removed:
                c = copper.get(x)
                if c is None:
                    err(where, "removes copper id %d, which does not exist" % x)
                elif c[0] != session:
                    err(where, "removes copper id %d of an earlier router session" % x)
                elif c[2]:
                    err(where, "removes copper id %d, already removed" % x)
                else:
                    if c[1] is not None and c[1] != d.net:
                        warn(where, "RIP of net %d removes copper id %d of net %d"
                             % (d.net, x, c[1]))
                    c[2] = True
                    if c[1] is not None and c[1] in since_snap:
                        since_snap[c[1]].discard(x)
            if removed or snapped:
                if live != removed:
                    warn(where, "removed %r, expected %r" % (removed, live))
                since_snap.pop(d.net, None)
            if res.live:
                res.rip(d.net)
        elif tag == "DROP":
            j = k - 1
            seen = []
            while j >= 0 and chunks[j].tag in ("SRCH", "CMIT") and chunks[j].data is not None \
                    and chunks[j].data.ctx == 2:
                seen.append(chunks[j].tag)
                j -= 1
            seen.reverse()
            if plne is not None:            # refused paths are searched again (18.14)
                ok = (seen[-1:] == ["CMIT"] and len(seen) > 1 and "CMIT" not in seen[:-1]) \
                    if d.ok == 1 else "CMIT" not in seen
            else:
                ok = seen in (["SRCH", "CMIT"], ["SRCH", "SRCH", "CMIT"]) if d.ok == 1 else \
                    (len(seen) in (0, 1, 2) and "CMIT" not in seen)
            if not ok:
                warn(where, "preceded by %r" % seen)
        elif tag == "END ":
            if k != len(chunks) - 1:
                warn(where, "END is not the last chunk")
            if d.searches != n_srch or d.routes != n_rnb:
                warn(where, "END counts %d / %d, file has %d / %d"
                     % (d.searches, d.routes, n_srch, n_rnb))
            if d.expanded_total != exp_total or d.trace_entries != tr_total:
                warn(where, "END totals differ from the SRCH chunks")
    if levels:
        return [t for w, t in out if not w], [t for w, t in out if w]
    return ["warning: " + t if w else t for w, t in out]


# -- summary / dump -----------------------------------------------------------------
def summary(trace):
    """A dict of counts for the command line."""
    counts = {}
    s = SimpleNamespace(searches=0, found=0, errors=0, repeats=0, expanded=0, trace_entries=0,
                        trace_total=0, nets=set(), routed=set(), rnb=0, failed_pads=0, rips=0,
                        drop_failed=0, copper=0, runs=0)
    end = None
    for ch in trace.chunks:
        counts[ch.tag] = counts.get(ch.tag, 0) + 1
        d = ch.data
        if d is None:
            continue
        if ch.tag == "SRCH":
            s.searches += 1
            s.found += bool(d.flags & S_FOUND)
            s.errors += bool(d.flags & S_ERROR)
            s.repeats += d.repeat_of != NONE32
            s.expanded += max(d.expanded, 0)
            s.trace_entries += d.ntrace
            s.trace_total += d.ntrace_total
        elif ch.tag == "NETS":
            s.nets.update(code for code, _ in d.entries)
        elif ch.tag == "RNB ":
            s.rnb += 1
            s.routed.add(d.net)
        elif ch.tag == "RNE ":
            s.failed_pads += len(d.failed)
        elif ch.tag == "RIP ":
            s.rips += 1
        elif ch.tag == "DROP":
            s.drop_failed += d.ok != 1
        elif ch.tag in ("CMIT", "VIA ") and (ch.tag == "CMIT" or d.added):
            s.copper += 1
        elif ch.tag == "RUN ":
            s.runs += 1
        elif ch.tag == "END ":
            end = d
    run = next((ch.data for ch in reversed(trace.chunks) if ch.tag == "RUN " and ch.data), None)
    layers = "no RUN" if run is None else "%d layers: %s" % (run.nl, ", ".join(run.layer_name))
    return dict(size=trace.size, complete=trace.complete, chunks=len(trace.chunks), counts=counts,
                format=trace.header.major if trace.header is not None else None, layers=layers,
                runs=s.runs, searches=s.searches, found=s.found, search_errors=s.errors,
                repeats=s.repeats, expanded=s.expanded, trace_entries=s.trace_entries,
                trace_total=s.trace_total, named_nets=len(s.nets), route_net_calls=s.rnb,
                routed_nets=len(s.routed), failed_pads=s.failed_pads, drop_failed=s.drop_failed,
                rip_chunks=s.rips, copper_items=s.copper,
                end_failed=None if end is None else end.nfailed,
                end_rips=None if end is None else end.rips, errors=list(trace.errors))


def _describe(ch):
    d = ch.data
    if d is None:
        return ch.error or "(unknown tag, skipped)"
    tag = ch.tag
    if tag == "RUN ":
        text = "%dx%d nd=%d cell=%g via_cost=%d max_rips=%d producer=%r" % (
            d.nx, d.ny, d.nd, d.cell, d.via_cost, d.max_rips, d.producer)
        if hasattr(d, "layer_mode"):        # 2.0
            text += " nl=%d nlev=%d layers %s" % (d.nl, d.nlev, ", ".join(
                "%s(%s)" % (n, LAYER_MODES[m] if m < len(LAYER_MODES) else m)
                for n, m in zip(d.layer_name, d.layer_mode)))
        return text
    if tag == "NETS":
        return "%d names" % len(d.entries)
    if tag == "PAD ":
        return "net %d layers %d (%g, %g)%s%s" % (
            d.net, d.layers, d.cx, d.cy, "" if d.cls is None else " class %d" % d.cls,
            " allow_vias" if d.pflags & P_ALLOW_VIAS else "")
    if tag == "RECT":
        return "op %d net %d layers %d (%g, %g)-(%g, %g)" % (d.op, d.net, d.layers, d.x0, d.y0,
                                                              d.x1, d.y1)
    if tag == "DISC":
        return "net %d layer %d (%d, %d) r %d/%d" % (d.net, d.layer, d.i, d.j, d.r_t, d.r_w)
    if tag == "VIA ":
        return "copper %s net %d (%d, %d) added %d%s" % (
            "-" if d.copper_id == NONE32 else d.copper_id, d.net, d.i, d.j, d.added,
            "" if d.cls is None else " class %d" % d.cls)
    if tag == "GRDS":
        if hasattr(d, "grids") and hasattr(d, "nl"):        # 2.0
            return "which %d nc %d nl %d nlev %d label %r%s" % (
                d.which, d.nc, d.nl, d.nlev, d.label,
                " planes %d" % (1 + len(d.planes)) if d.planes else "")
        return "which %d nc %d label %r" % (d.which, d.nc, d.label)
    if tag == "RNB ":
        return "route %d net %d %r %d pads%s" % (d.route_id, d.net, d.name, len(d.pads),
                                                  " wide" if d.wide else "")
    if tag == "RNE ":
        return "route %d net %d status %d ripped %r failed %r" % (d.route_id, d.net, d.status,
                                                                 d.ripped, d.failed)
    if tag == "SRCH":
        names = ("wide", "goal", "max", "via_goal", "relax", "found", "new_via", "costs", "ERROR",
                 "trace")
        fl = ",".join(n for k, n in enumerate(names) if d.flags >> k & 1)
        rep = "" if d.repeat_of == NONE32 else " repeat_of %d" % d.repeat_of
        if hasattr(d, "fixed_len"):         # 2.0: the query
            q = [" level %d via_level %d" % (d.level, d.via_level)]
            if d.layer_mask != NONE32:
                q.append(" mask %#x" % d.layer_mask)
            if d.via_cost >= 0:
                q.append(" via_cost %d" % d.via_cost)
            if d.max_expand:
                q.append(" max_expand %d" % d.max_expand)
            if d.nban:
                q.append(" bans %d" % d.nban)
            if d.qflags & Q_NO_VIA:
                q.append(" no_via")
            if d.via_plane:
                q.append(" via_plane %d" % d.via_plane)
            if getattr(d, "links_mask", None) is not None:      # PLNE sessions (18.14)
                q.append(" links %#x seeds %d via_bans %d" % (d.links_mask, d.nseed, d.nvban))
            st = {0: "exhausted", 1: "found", 2: "max_cost", 3: "max_expand", NONE32: "error"}
            q.append(" status %s" % st.get(d.status, d.status))
            rep += "".join(q)
        return "search %d net %d ctx %d [%s] cost %d expanded %d path %d trace %d/%d%s" % (
            d.search_id, d.net, d.ctx, fl, d.cost, d.expanded, d.npath, d.ntrace, d.ntrace_total,
            rep)
    if tag == "CMIT":
        return "copper %d net %d ctx %d path %d stubs %d vias %d w %g%s" % (
            d.copper_id, d.net, d.ctx, len(d.path), len(d.stubs), len(d.vias), d.width_mm,
            " class %d" % (d.cls - 1) if d.cls else "")
    if tag == "RBLD":
        return "route %s drop %r nets %r" % ("-" if d.route_id == NONE32 else d.route_id, d.names,
                                             d.nets)
    if tag == "RIP ":
        return "net %d ctx %d removed %r" % (d.net, d.ctx, d.removed)
    if tag == "DROP":
        return "net %d %r pad %r ok %d" % (d.net, d.name, d.pad_label, d.ok)
    if tag == "MARK":
        return "%s %r" % ("phase" if d.level == 0 else "note", d.text)
    if tag == "NSET":
        text = "net %d%s via_cost %d" % (d.net, " no_via" if d.nflags & N_NO_VIA else "",
                                         d.via_cost)
        if d.nflags & N_MAX_RIPS:
            text += " max_rips %d" % d.max_rips
        if d.nflags & N_NO_LINKS:
            text += " no_links"
        if d.cls is not None:
            text += " class %d%s" % (d.cls, " allow_fallback" if d.nflags & N_ALLOW_FALLBACK
                                     else "")
        return text
    if tag == "CLSS":
        return "%d classes (default %r), %d levels, %d via sizes: %s" % (
            len(d.names), d.default, d.nlev, d.nplanes, ", ".join(
                "%s %g/%g" % (n, d.cls[n]["track"], d.cls[n]["clearance"]) for n in d.names))
    if tag == "PLNE":
        return "link_retries %d; " % d.link_retries + "; ".join(
            "layer %d%s%s" % (e.layer, " links %g mm" % e.link_max if e.eflags & E_LINKS else "",
                              " plane of net %d neck %g mm" % (e.plane_net, e.min_neck)
                              if e.eflags & E_PLANE else "") for e in d.entries)
    if tag == "FIXD":
        k = FIXD_KINDS[d.kind] if d.kind < len(FIXD_KINDS) else "kind %d" % d.kind
        if d.kind == F_VIA:
            return "piece %d net %d via at (%g, %g) %g / %g" % (d.piece, d.net, d.x0, d.y0,
                                                               d.width, d.drill)
        return "piece %d net %d %s layer %d (%g, %g) - (%g, %g) w %g" % (
            d.piece, d.net, k, d.layer, d.x0, d.y0, d.x1, d.y1, d.width)
    if tag == "RSRV":
        k = RSRV_KINDS[d.kind] if d.kind < len(RSRV_KINDS) else "kind %d" % d.kind
        what = ("%d cells, radii %s" % (len(d.cells), d.rad)) if d.kind == 0 else \
            ("layers %#x box %r" % (d.layers, d.box))
        return "reservation %d net %d %s: %s, %d anchors%s" % (
            d.rid, d.net, k, what, len(d.anchors), " (used)" if d.rflags & R_USED else "")
    if tag == "RLSE":
        return "reservation %d net %d released" % (d.rid, d.net)
    if tag == "BVIA":
        return "no vias in cells %r on %d plane%s%s" % (
            d.box, d.nplanes, "s" if d.nplanes != 1 else "",
            "" if d.net == BLOCK else " for net %d" % d.net)
    if tag == "LOCK":
        return "net %d %s" % (d.net, {L_LOCK: "lock", L_UNLOCK: "unlock"}.get(d.op,
                                                                             "op %d" % d.op))
    if tag == "ROUT":
        return "%d segments, %d vias" % (len(d.segs), len(d.vias))
    if tag == "BRD ":
        return "label %r: %d layers, %d nets, %d footprints, %d records" % (
            d.label, len(d.layers), len(d.nets), len(d.footprints), len(d.records))
    if tag == "END ":
        return "searches %d routes %d failed %d rips %d" % (d.searches, d.routes, d.nfailed, d.rips)
    return ""


def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m gridrouter.tracefile",
                                 description="Inspect a gridrouter trace file (.grtrace).")
    ap.add_argument("command", choices=("summary", "dump", "check"))
    ap.add_argument("file")
    a = ap.parse_args(argv)
    try:
        tr = read_trace(a.file)
    except (OSError, ValueError) as e:      # unreadable, or not a trace file
        print("%s: %s: %s" % (ap.prog, a.file, e), file=sys.stderr)
        return 1
    if a.command == "dump":
        if tr.header is not None:
            print("header: version %d.%d, opened %s" % (
                tr.header.major, tr.header.minor,
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(tr.header.open_time))))
        for ch in tr.chunks:
            print("%10d  %10.4f  %s %8d  %s" % (ch.offset, ch.t, ch.tag, ch.length, _describe(ch)))
        if not tr.complete:
            print("(no END: incomplete run; %d bytes after the last complete chunk)"
                  % (tr.size - tr.off))
        for e in tr.errors:
            print("ERROR:", e)
        return 1 if tr.errors else 0
    if a.command == "check":
        errs, warns = check(tr, levels=True)
        probs = list(tr.errors) + errs
        for p in probs:
            print(p)
        for w in warns:
            print("warning:", w)
        print("%s: %d chunks, %s, %d problems%s" % (
            a.file, len(tr.chunks), "complete" if tr.complete else "incomplete", len(probs),
            ", %d warnings" % len(warns) if warns else ""))
        return 1 if probs else 0
    s = summary(tr)
    print("file:            %s (%d bytes, %.2f MB)" % (a.file, s["size"], s["size"] / 1e6))
    print("complete:        %s" % ("yes (END present)" if s["complete"] else "no"))
    print("chunks:          %d" % s["chunks"])
    for tag in sorted(s["counts"]):
        print("    %-6r %d" % (tag, s["counts"][tag]))
    if s["format"] == 2:
        print("format:          2.0, %s" % s["layers"])
    print("router sessions: %d" % s["runs"])
    print("searches:        %d (%d found a path, %d raised, %d repeats)" % (
        s["searches"], s["found"], s["search_errors"], s["repeats"]))
    print("expanded states: %d" % s["expanded"])
    print("trace entries:   %d stored, %d counted" % (s["trace_entries"], s["trace_total"]))
    print("nets:            %d named, %d routed in %d route_net calls" % (
        s["named_nets"], s["routed_nets"], s["route_net_calls"]))
    print("copper items:    %d" % s["copper_items"])
    print("rip chunks:      %d" % s["rip_chunks"])
    print("failures:        %d failed route_net pads, %d failed plane drops; END: %s failed, "
          "%s rips" % (s["failed_pads"], s["drop_failed"], s["end_failed"], s["end_rips"]))
    for e in s["errors"]:
        print("ERROR:", e)
    return 1 if s["errors"] else 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
