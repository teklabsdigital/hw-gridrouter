"""gridrouter - fast PCB grid (maze) router: two layers by default, 2 to 8 with layers=.

A C core (gridrouter.c, loaded with ctypes) owns the occupancy grids and runs
the A* search, the claims and the rip-up; this module keeps the light
bookkeeping (edges, pad stubs, vias, the routing log) and the per-net driver
logic (route_net, drop_to_plane) in Python.  Standard library only.

The behaviour follows the pure-Python Router of obd2_dongle/scripts/gen_pcb.py; the
differences are listed in README.md.  The shared library is compiled on
first use (or when gridrouter.c / gridrouter.h is newer than it) with the
system C compiler.
"""
import array
import collections
import copy
import ctypes
import math
import os
import subprocess
import sys
import warnings
from types import SimpleNamespace

__all__ = ["Router", "BLOCK", "build", "make_dirs", "make_step", "make_turn", "disc",
           "default_layer_names", "RouterError", "GridrouterWarning"]

BLOCK = 1 << 30

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_HERE, "gridrouter.c")
_HDR = os.path.join(_HERE, "gridrouter.h")
if sys.platform == "win32":
    _LIBNAME = "gridrouter.dll"
elif sys.platform == "darwin":
    _LIBNAME = "libgridrouter.dylib"
else:
    _LIBNAME = "libgridrouter.so"
_ERRORS = {-1: "bad argument", -2: "out of memory", -3: "path cost overflowed 31 bits",
           -4: "not allowed before snapshot()"}


class RouterError(RuntimeError):
    pass


class GridrouterWarning(UserWarning):
    """Category of the warnings Router.on_warning gives by default (warnings.warn)."""


def _lib_path():
    return os.environ.get("GRIDROUTER_LIB") or os.path.join(_HERE, _LIBNAME)


def build(force=False, quiet=True):
    """Compile the shared library if it is missing or older than the C source.

    Returns its path.  On macOS a universal (arm64 + x86_64) dylib is built so
    that it loads in any Python; override with GRIDROUTER_ARCHS="arm64".
    The compiler is $CC or cc; on Windows $CC, else the first of cl (MSVC, from a
    Developer Command Prompt), gcc and clang found on PATH.
    """
    lib = _lib_path()
    src_time = max(os.path.getmtime(_SRC), os.path.getmtime(_HDR))
    if not force and os.path.exists(lib) and os.path.getmtime(lib) >= src_time:
        return lib
    if sys.platform == "win32":
        return _build_windows(lib)
    cc = os.environ.get("CC", "cc")
    if sys.platform == "darwin":
        archs = os.environ.get("GRIDROUTER_ARCHS", "arm64 x86_64").split()
        flags = ["-dynamiclib"]
        for a in archs:
            flags += ["-arch", a]
    else:
        flags = ["-shared", "-fPIC"]
    tmp = "%s.%d.tmp" % (lib, os.getpid())
    extra = os.environ.get("GRIDROUTER_CFLAGS", "").split()
    cmd = [cc, "-O2", "-std=c99", "-Wall", "-Wextra", *flags, *extra, "-o", tmp, _SRC]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RouterError("building %s failed:\n%s\n%s" % (lib, " ".join(cmd), res.stdout))
    if res.stdout and not quiet:
        print(res.stdout, file=sys.stderr)
    os.replace(tmp, lib)                # atomic: a running process keeps its old copy
    return lib


def _build_windows(lib):
    """gridrouter.dll with MSVC (cl) or a gcc / clang (MinGW, MSYS2, LLVM) on PATH.
    The compiler must target the same architecture as this Python (64-bit for 64-bit)."""
    import shutil
    import tempfile
    names = [os.environ["CC"]] if os.environ.get("CC") else ["cl", "gcc", "clang"]
    cc = next((shutil.which(n) for n in names if shutil.which(n)), None)
    if cc is None:
        raise RouterError(
            "no C compiler found to build %s (tried %s).  Install Visual Studio Build Tools and run "
            "from an 'x64 Native Tools Command Prompt', or put MinGW-w64 gcc or LLVM clang on PATH, "
            "or set CC.  Or build gridrouter.dll elsewhere and set GRIDROUTER_LIB to its path."
            % (lib, ", ".join(names)))
    extra = os.environ.get("GRIDROUTER_CFLAGS", "").split()
    tmpdir = tempfile.mkdtemp()
    out = os.path.join(tmpdir, "gridrouter.dll")
    if os.path.splitext(os.path.basename(cc))[0].lower() in ("cl", "clang-cl"):
        cmd = [cc, "/nologo", "/O2", "/LD", "/W3", *extra, _SRC, "/Fe" + out, "/Fo" + tmpdir + os.sep]
    else:
        cmd = [cc, "-O2", "-std=c99", "-Wall", "-Wextra", "-shared", *extra, "-o", out, _SRC]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True, encoding="utf-8", errors="replace", cwd=tmpdir)
        if res.returncode != 0 or not os.path.exists(out):
            raise RouterError("building %s failed:\n%s\n%s" % (lib, " ".join(cmd), res.stdout))
        shutil.copyfile(out, lib)       # a DLL in use cannot be replaced: close other Pythons first
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return lib


class _Query(ctypes.Structure):
    """rt_query (gridrouter.h): the arguments of rt_search_ml."""
    _fields_ = [("net", ctypes.c_int32), ("level", ctypes.c_int32), ("via_level", ctypes.c_int32),
                ("has_goal", ctypes.c_int32), ("gi", ctypes.c_int32), ("gj", ctypes.c_int32),
                ("has_max", ctypes.c_int32), ("via_goal", ctypes.c_int32),
                ("relax", ctypes.c_int32), ("no_via", ctypes.c_int32),
                ("via_cost", ctypes.c_int32), ("layer_mask", ctypes.c_uint32),
                ("max_cost", ctypes.c_int64), ("max_expand", ctypes.c_int64),
                ("src", ctypes.c_void_p), ("tgt", ctypes.c_void_p), ("ban", ctypes.c_void_p),
                ("nsrc", ctypes.c_int32), ("ntgt", ctypes.c_int32), ("nban", ctypes.c_int32),
                ("via_plane", ctypes.c_int32), ("links_mask", ctypes.c_uint32),
                ("nseed", ctypes.c_int32), ("seed", ctypes.c_void_p), ("vban", ctypes.c_void_p),
                ("nvban", ctypes.c_int32)]


class _Result(ctypes.Structure):
    """rt_result (gridrouter.h): what rt_search_ml returns besides the path."""
    _fields_ = [("cost", ctypes.c_int64), ("expanded", ctypes.c_int64),
                ("new_via", ctypes.c_int32), ("status", ctypes.c_int32), ("npath", ctypes.c_int32)]


_MODES = {"route": 0, "links": 1, "none": 2}
_MAXL = 8                                   # RT_MAXL (gridrouter.h)
_MAXLEV = 8                                 # RT_MAXLEV
_MAXNV = 8                                  # RT_MAXNV
_NOCELLS = array.array("i")

_lib = None


def _load():
    global _lib
    if _lib is not None:
        return _lib
    L = ctypes.CDLL(build())
    i32, i64, p32 = ctypes.c_int32, ctypes.c_int64, ctypes.POINTER(ctypes.c_int32)
    vp = ctypes.c_void_p
    sigs = {
        "rt_new": (vp, [i32, i32, i32, p32, p32, p32, p32, i32, i32, i32, i32, i32]),
        "rt_new_ml": (vp, [i32, i32, i32, p32, p32, i32, i32, p32, p32, p32, p32, i32, i32, i32,
                           i32]),
        "rt_free": (None, [vp]),
        "rt_set_via_base": (ctypes.c_int, [vp, i32]),
        "rt_grid": (vp, [vp, i32, i32]),
        "rt_hard": (vp, [vp, i32, i32]),
        "rt_novia": (vp, [vp]),
        "rt_hard_novia": (vp, [vp]),
        "rt_set_novia_planes": (ctypes.c_int, [vp, i32]),
        "rt_novia_planes": (ctypes.c_int, [vp]),
        "rt_novia_plane": (vp, [vp, i32]),
        "rt_hard_novia_plane": (vp, [vp, i32]),
        "rt_claim_rect": (ctypes.c_int, [vp, i32, i32, i32, i32, i32, i32, i32]),
        "rt_novia_rect": (ctypes.c_int, [vp, i32, i32, i32, i32]),
        "rt_novia_rect_n": (ctypes.c_int, [vp, i32, i32, i32, i32, i32]),
        "rt_claim_disc": (ctypes.c_int, [vp, i32, i32, i32, i32, i32, i32]),
        "rt_claim_path": (ctypes.c_int, [vp, i32, vp, i32, i32, i32]),
        "rt_add_via": (ctypes.c_int, [vp, i32, i32, i32, i32, i32, i32]),
        "rt_claim_disc_ml": (ctypes.c_int, [vp, i32, i32, i32, i32, p32]),
        "rt_claim_path_ml": (ctypes.c_int, [vp, i32, vp, i32, p32]),
        "rt_add_via_ml": (ctypes.c_int, [vp, i32, i32, i32, p32, i32]),
        "rt_add_via_nv": (ctypes.c_int, [vp, i32, i32, i32, p32, p32]),
        "rt_snapshot": (ctypes.c_int, [vp]),
        "rt_snapped": (ctypes.c_int, [vp]),
        "rt_rip": (ctypes.c_int, [vp, i32]),
        "rt_pin": (ctypes.c_int, [vp, i32]),
        "rt_unpin": (ctypes.c_int, [vp, i32]),
        "rt_pinned": (ctypes.c_int, [vp, i32]),
        "rt_has_base": (ctypes.c_int, [vp]),
        "rt_reserve": (ctypes.c_int, [vp, i32]),
        "rt_res_cells": (ctypes.c_int, [vp, i32, i32, vp, i32]),
        "rt_res_path": (ctypes.c_int, [vp, i32, vp, i32, p32]),
        "rt_res_rect": (ctypes.c_int, [vp, i32, i32, i32, i32, i32, i32]),
        "rt_res_set": (ctypes.c_int, [vp, i32, i32]),
        "rt_res_state": (ctypes.c_int, [vp, i32]),
        "rt_res_count": (ctypes.c_int, [vp, i32]),
        "rt_release": (ctypes.c_int, [vp, i32]),
        "rt_res_at": (ctypes.c_int, [vp, i32, i32]),
        "rt_block_vias": (ctypes.c_int, [vp, i32, i32, i32, i32, i32, i32]),
        "rt_owned_count": (ctypes.c_int, [vp, i32]),
        "rt_via_ok": (ctypes.c_int, [vp, i32, i32]),
        "rt_via_ok_ml": (ctypes.c_int, [vp, i32, i32, i32]),
        "rt_via_ok_nv": (ctypes.c_int, [vp, i32, i32, i32, i32]),
        "rt_owners": (ctypes.c_int, [vp, i32, vp, i32, vp, i32]),
        "rt_path_free": (ctypes.c_int, [vp, i32, vp, i32, i32]),
        "rt_search": (ctypes.c_int, [vp, i32, vp, i32, vp, i32, i32, i32, i32, i32, i32, i64,
                                     i32, i32, ctypes.POINTER(i64), ctypes.POINTER(i32),
                                     ctypes.POINTER(i64)]),
        "rt_search_ml": (ctypes.c_int, [vp, ctypes.POINTER(_Query), ctypes.POINTER(_Result)]),
        "rt_set_cut_planes": (ctypes.c_int, [vp, i32]),
        "rt_cut_planes": (ctypes.c_int, [vp]),
        "rt_cut_plane": (vp, [vp, i32]),
        "rt_hard_cut_plane": (vp, [vp, i32]),
        "rt_set_plane": (ctypes.c_int, [vp, i32, vp, i32, i32]),
        "rt_cut_disc": (ctypes.c_int, [vp, i32, i32, i32, i32, i32]),
        "rt_cut_path": (ctypes.c_int, [vp, i32, i32, i32, vp, i32, i32]),
        "rt_cut_rect": (ctypes.c_int, [vp, i32, i32, i32, i32, i32]),
        "rt_plane_split": (ctypes.c_int, [vp, i32, vp, vp, i32, i32, p32]),
        "rt_set_links_area": (ctypes.c_int, [vp, i32, vp, i32]),
        "rt_links_mask": (ctypes.c_int, [vp, i32, vp, i32, vp]),
        "rt_claim_cells": (ctypes.c_int, [vp, i32, i32, vp, i32]),
        "rt_set_cells": (ctypes.c_int, [vp, i32, i32, vp, i32]),
        "rt_get_path": (ctypes.c_int, [vp, vp, i32]),
        "rt_last_status": (ctypes.c_int, [vp]),
        "rt_stats": (None, [vp, vp]),
    }
    for name, (res, args) in sigs.items():
        f = getattr(L, name)
        f.restype = res
        f.argtypes = args
    _lib = L
    return L


def _check(rc):
    if rc < 0:
        raise RouterError(_ERRORS.get(rc, "error %d" % rc))
    return rc


def _cells(items, nc):
    """[(layer, idx)] -> (int32 array, pointer) in the C encoding layer * nc + idx."""
    a = array.array("i", [l * nc + i for l, i in items])
    if not a:
        return a, None
    return a, a.buffer_info()[0]


# -- cost tables (same formulas as gen_pcb.py) --------------------------------
def make_dirs(strict):
    """Direction list [(dx, dy, base cost)]: 4 directions if strict, else 8."""
    if strict:
        return [(1, 0, 10), (-1, 0, 10), (0, 1, 10), (0, -1, 10)]
    return [(1, 0, 10), (-1, 0, 10), (0, 1, 10), (0, -1, 10),
            (1, 1, 14), (1, -1, 14), (-1, 1, 14), (-1, -1, 14)]


def make_step(dirs, wrong_way, diagonal, prefer=("x", "y")):
    """STEP[layer][dir], one row per entry of prefer (default: layer 0 prefers x, layer 1
    prefers y).  prefer[k]: "x" or "y" (steps across it cost wrong_way times more), or None
    (no preferred direction).  A diagonal step costs diagonal times more.  wrong_way and
    diagonal: one number for every layer, or a list with one per layer."""
    n = len(prefer)
    ww = list(wrong_way) if isinstance(wrong_way, (list, tuple)) else [wrong_way] * n
    dg = list(diagonal) if isinstance(diagonal, (list, tuple)) else [diagonal] * n
    if len(ww) != n or len(dg) != n:
        raise ValueError("wrong_way and diagonal: one number, or one per layer (%d)" % n)
    rows = []
    for k, p in enumerate(prefer):
        if p not in ("x", "y", None):
            raise ValueError("preferred direction %r: not 'x', 'y' or None" % (p,))
        out = []
        for dx, dy, c in dirs:
            if dx and dy:
                f = dg[k]
            elif p is None or (dx if p == "x" else dy):
                f = 1.0
            else:
                f = ww[k]
            out.append(int(round(c * f)))
        rows.append(out)
    return rows


_LAYER_KEYS = ("name", "dir", "wrong_way", "diagonal", "mode")
# a plane on the layer (README "Links layers and planes"): its net, where it may be, the neck
# width that counts as a split, its clearance to other copper and the via antipad
_PLANE_KEYS = ("plane_net", "outline", "keepout", "min_neck", "clearance", "antipad")
# a links layer's runs: where they may go and how long one may be
_LINK_KEYS = ("areas", "link_max")
# the layer modes that may carry a plane definition (the split check follows the plane
# definition, not the mode; a plane on a layer of mode "none" is checked against vias only,
# since nothing routes on that layer)
_PLANE_MODES = ("links", "none")
LINK_DEFAULTS = {"link_max": 3.0, "min_neck": 1.0, "clearance": None, "antipad": None}
_LEGACY_PLANE_CLEARANCE = 0.2               # the plane clearance of a router without classes


def default_layer_names(nl):
    """KiCad copper layer names of nl router layers: F.Cu, In1.Cu .. In(nl-2).Cu, B.Cu."""
    return ["F.Cu"] + ["In%d.Cu" % k for k in range(1, nl - 1)] + ["B.Cu"]


def _layer_specs(layers, wrong_way, diagonal):
    """(names, prefer, wrong_way per layer, diagonal per layer, modes, extras) of a layers=
    list; extras[k]: the layer's plane and links keys (a dict, empty if none)."""
    if isinstance(layers, (str, bytes, dict)) or not hasattr(layers, "__len__"):
        raise ValueError("layers: a list of 2 to %d dicts" % _MAXL)
    nl = len(layers)
    if not 2 <= nl <= _MAXL:
        raise ValueError("layers: %d layers; 2 to %d are supported" % (nl, _MAXL))
    names, prefer, ww, dg, modes, extras = [], [], [], [], [], []
    default = default_layer_names(nl)
    known = _LAYER_KEYS + _PLANE_KEYS + _LINK_KEYS
    for k, spec in enumerate(layers):
        spec = {} if spec is None else spec
        if not isinstance(spec, dict):
            raise ValueError("layers[%d]: a dict, not %r" % (k, spec))
        bad = sorted(set(spec) - set(known))
        if bad:
            raise ValueError("layers[%d]: unknown key %s (known: %s)"
                             % (k, ", ".join(map(repr, bad)), ", ".join(known)))
        name = spec.get("name", default[k])
        if not isinstance(name, str) or not name:
            raise ValueError("layers[%d]: name %r is not a non-empty string" % (k, name))
        d = spec.get("dir", "x" if k % 2 == 0 else "y")
        if d not in ("x", "y", None):
            raise ValueError("layers[%d]: dir %r is not 'x', 'y' or None" % (k, d))
        mode = spec.get("mode", "route")
        if mode not in _MODES:
            raise ValueError("layers[%d]: mode %r is not one of %s"
                             % (k, mode, ", ".join(_MODES)))
        names.append(name)
        prefer.append(d)
        ww.append(spec.get("wrong_way", wrong_way))
        dg.append(spec.get("diagonal", diagonal))
        modes.append(mode)
        extras.append(_layer_extra(k, mode, spec))
    if len(set(names)) != nl:
        raise ValueError("layers: names must differ (%s)" % ", ".join(names))
    if all(m == "none" for m in modes):
        raise ValueError("layers: every layer has mode 'none'; nothing could be routed")
    for k in range(nl):
        for what, v in (("wrong_way", ww[k]), ("diagonal", dg[k])):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not v >= 0:
                raise ValueError("layers[%d]: %s %r is not a number >= 0" % (k, what, v))
    return names, prefer, ww, dg, modes, extras


def _layer_extra(k, mode, spec):
    """The checked plane and links keys of layer k (mode, its dict): {} if it has none."""
    links = {x: spec[x] for x in _LINK_KEYS if x in spec}
    plane = {x: spec[x] for x in _PLANE_KEYS if x in spec}
    if links and mode != "links":
        raise ValueError("layers[%d]: %s only on a layer of mode 'links'"
                         % (k, " and ".join(sorted(links))))
    if plane and mode not in _PLANE_MODES:
        raise ValueError("layers[%d]: %s only on a layer of mode %s"
                         % (k, ", ".join(sorted(plane)), " or ".join(map(repr, _PLANE_MODES))))
    if plane and "plane_net" not in plane:
        raise ValueError("layers[%d]: %s need plane_net" % (k, ", ".join(sorted(plane))))
    out = {}
    if mode == "links":
        lm = links.get("link_max", LINK_DEFAULTS["link_max"])
        if isinstance(lm, bool) or not isinstance(lm, (int, float)) or not 0 < lm < 1e6:
            raise ValueError("layers[%d]: link_max %r is not a number > 0 (mm)" % (k, lm))
        out.update(link_max=float(lm), areas=_shape_arg(k, "areas", links.get("areas")))
    if plane:
        net = plane["plane_net"]
        if isinstance(net, bool) or not isinstance(net, int) or not 0 < net < BLOCK:
            raise ValueError("layers[%d]: plane_net %r is not an int from 1 to BLOCK - 1"
                             % (k, net))
        mn = plane.get("min_neck", LINK_DEFAULTS["min_neck"])
        if isinstance(mn, bool) or not isinstance(mn, (int, float)) or not 0 <= mn < 1e6:
            raise ValueError("layers[%d]: min_neck %r is not a number >= 0 (mm)" % (k, mn))
        cl = plane.get("clearance")
        if cl is not None and (isinstance(cl, bool) or not isinstance(cl, (int, float)) or
                               not 0 <= cl < 1e6):
            raise ValueError("layers[%d]: clearance %r is not None or a number >= 0 (mm)"
                             % (k, cl))
        ap = plane.get("antipad")
        aps = ap.values() if isinstance(ap, dict) else () if ap is None else (ap,)
        for v in aps:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 1e6:
                raise ValueError("layers[%d]: antipad %r: None, a number > 0 (mm) or "
                                 "{class: mm}" % (k, ap))
        out.update(plane_net=net, min_neck=float(mn), clearance=None if cl is None else float(cl),
                   antipad=dict(ap) if isinstance(ap, dict) else None if ap is None else float(ap),
                   outline=_shape_arg(k, "outline", plane.get("outline")),
                   keepout=_shape_arg(k, "keepout", plane.get("keepout")))
    return out


def _shape_arg(k, what, v):
    """A cell set argument (outline, keepout, areas) checked for its form: None, a bytes-like
    cell mask (one byte per cell, checked against the grid later) or a list of polygons in mm,
    each a list of at least 3 (x, y)."""
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v)
    try:
        polys = [[(float(x), float(y)) for x, y in poly] for poly in v]
    except (TypeError, ValueError):
        polys = None
    if polys is None or any(len(poly) < 3 for poly in polys) or \
            any(not math.isfinite(c) for poly in polys for pt in poly for c in pt):
        raise ValueError("layers[%d]: %s: None, a cell mask (bytes, one per cell) or a list of "
                         "polygons, each a list of at least 3 (x, y) points in mm" % (k, what))
    return polys


def cell_mask(shape, nx, ny, cell, what="mask"):
    """bytes of nx * ny: 1 for each cell (i, j) (centre at (i * cell, j * cell) mm) inside a
    shape: a list of polygons in mm (each filled by the even-odd rule, the union of them), or
    a cell mask (bytes, any non-zero is 1).  None: every cell."""
    nc = nx * ny
    if shape is None:
        return b"\x01" * nc
    if isinstance(shape, (bytes, bytearray, memoryview)):
        b = bytes(shape)
        if len(b) != nc:
            raise ValueError("%s: a cell mask of %d bytes for a grid of %d cells"
                             % (what, len(b), nc))
        return bytes(1 if x else 0 for x in b)
    out = bytearray(nc)
    for poly in shape:
        pts = [(float(x), float(y)) for x, y in poly]
        edges = list(zip(pts, pts[1:] + pts[:1]))
        for j in range(ny):
            y = j * cell
            xs = sorted(x0 + (y - y0) * (x1 - x0) / (y1 - y0) for (x0, y0), (x1, y1) in edges
                        if (y0 <= y < y1) or (y1 <= y < y0))
            row = j * nx
            for a, b in zip(xs[0::2], xs[1::2]):        # inside: a <= x < b
                i0 = max(0, int(math.ceil(a / cell - 1e-9)))
                i1 = min(nx - 1, int(math.ceil(b / cell - 1e-9)) - 1)
                for i in range(i0, i1 + 1):
                    out[row + i] = 1
    return bytes(out)


def _cost(v, what):
    if isinstance(v, bool) or int(v) != v or not 0 <= int(v) < 1 << 31:
        raise ValueError("%s %r: costs are integers from 0 to 2^31 - 1" % (what, v))
    return int(v)


def _layer_cost(layer_cost, nl, via_cost):
    """nl x nl [from][to] layer-change costs from a layer_cost= argument (see Router)."""
    if layer_cost is None:
        return [[via_cost] * nl for _ in range(nl)]
    if isinstance(layer_cost, dict):
        if set(layer_cost) != {"per_layer"}:
            raise ValueError("layer_cost: a dict must be {'per_layer': [one cost per layer]}")
        e = list(layer_cost["per_layer"])
        if len(e) != nl:
            raise ValueError("layer_cost per_layer: %d costs for %d layers" % (len(e), nl))
        e = [_cost(x, "layer_cost per_layer") for x in e]
        return [[_cost(via_cost + e[a] + e[b], "layer_cost") for b in range(nl)]
                for a in range(nl)]
    if isinstance(layer_cost, (list, tuple)):
        rows = [list(row) for row in layer_cost]
        if len(rows) != nl or any(len(row) != nl for row in rows):
            raise ValueError("layer_cost: a matrix must have %d rows of %d" % (nl, nl))
        return [[_cost(x, "layer_cost") for x in row] for row in rows]
    c = _cost(layer_cost, "layer_cost")
    return [[c] * nl for _ in range(nl)]


def make_turn(dirs, bend_45, bend_90):
    """TURN[incoming][outgoing], None = forbidden; row len(dirs) is a path start / after a via."""
    rows = []
    for ax, ay, _ in dirs:
        row = []
        for bx, by, _ in dirs:
            dot = (ax * bx + ay * by) / ((ax * ax + ay * ay) ** 0.5 * (bx * bx + by * by) ** 0.5)
            row.append(0 if dot > 0.9 else bend_45 if dot > 0.5 else bend_90 if dot > -0.1 else None)
        rows.append(row)
    rows.append([0] * len(dirs))
    return rows


_disc = {}
_DROP_BANS = 16             # drop_to_plane: refused via sites banned per width / class

# Router.set_net: every per-net setting and its default (a net with all of them at the
# default has no entry in Router._netopts).  via_cost -1: the router's own via costs;
# max_rips -1: no rip budget of the net's own (only the router's max_rips).
_NET_DEFAULTS = {"no_via": False, "via_cost": -1, "max_rips": -1}

# Rip-cycle detection (README "Rip-cycle detection"): the rip-ups route_net made since snapshot() that
# the detector looks back over, and how often a cycle must close before it is reported.
_RIP_CYCLE_WINDOW = 64
_RIP_CYCLE_REPEAT = 2


def _net_value(key, v):
    """A per-net setting (set_net) or search option (search, route_net) checked."""
    if key == "no_via":
        if not isinstance(v, bool):
            raise ValueError("no_via %r: True or False" % (v,))
        return v
    try:
        ok = not isinstance(v, bool) and int(v) == v and (v == -1 or 0 <= int(v) < 1 << 31)
    except (TypeError, ValueError):
        ok = False
    if not ok:
        if key == "max_rips":
            raise ValueError("max_rips %r: a whole number from 0 to 2^31 - 1, or -1 for no "
                             "budget of the net's own" % (v,))
        raise ValueError("via_cost %r: a whole number from 0 to 2^31 - 1, or -1 for the "
                         "router's own via costs" % (v,))
    return int(v)


def _warning_text(kind, payload):
    """The message the default Router.on_warning gives to warnings.warn."""
    if kind == "rip_budget":
        q = payload.get("queue_remaining")
        return ("gridrouter: rip-up budget used up (%d of %d rips) while routing %s; %s"
                % (payload["rips"], payload["max_rips"], payload["name"],
                   "queue remaining unknown" if q is None else "%s still queued" % (q,)))
    if kind == "net_rip_budget":
        q = payload.get("queue_remaining")
        return ("gridrouter: net %s's own rip-up budget used up (%d of %d rips) while routing "
                "%s; %s" % (payload["net"], payload["rips"], payload["max_rips"],
                            payload["name"], "queue remaining unknown" if q is None
                            else "%s still queued" % (q,)))
    if kind == "rip_cycle":
        a = payload["area"]
        return ("gridrouter: rip-up goes round in a cycle: nets %s rip each other again "
                "(while routing %s, rips %d), %s"
                % (", ".join("%s (%s)" % (n, nm) for n, nm in zip(payload["nets"],
                                                                  payload["names"])),
                   payload["name"], payload["rips"], "area unknown" if a is None else
                   "around x %.2f .. %.2f mm, y %.2f .. %.2f mm" % (a[0], a[2], a[1], a[3])))
    if kind == "plane_split":
        return ("gridrouter: %s of net %s splits the plane of net %s on %s (pieces %d -> %d; "
                "%d -> %d after the neck test); laid anyway"
                % (payload["what"], payload["net"], payload["plane_net"], payload["layer"],
                   payload["raw"][0], payload["raw"][1], payload["eroded"][0],
                   payload["eroded"][1]))
    if kind == "plane_baseline":
        return ("gridrouter: the plane of net %s on %s is in %d pieces (%d after the %g mm neck "
                "test) before routing" % (payload["net"], payload["layer"], payload["raw"],
                                          payload["eroded"], payload["min_neck"]))
    if kind == "direct_write":
        who = []
        if payload["nets"]:
            who.append("locked nets %s" % ", ".join(str(n) for n in payload["nets"]))
        if payload.get("reservations"):
            who.append("reservations %s" % ", ".join(str(n) for n in payload["reservations"]))
        return ("gridrouter: snapshot(): %d grid cells of %s held values that their "
                "claims do not give (a direct write to T / W / novia / hardT / hardW / hard_novia, "
                "which is not supported on cells of locked nets or reservations); the claims' "
                "values were kept" % (payload["cells"], " and ".join(who)))
    return "gridrouter: %s: %r" % (kind, payload)


def disc(r):
    """Cell offsets of a disc of radius r cells (same rule as the C core)."""
    if r not in _disc:
        _disc[r] = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                    if dx * dx + dy * dy < (r + 0.5) ** 2]
    return _disc[r]


# -- net classes (README "Net classes") -------------------------------------------------
_CLASS_KEYS = ("track", "clearance", "via_dia", "drill", "fallback")
RULE_DEFAULTS = {"hole_clearance": 0.25, "hole_to_hole": 0.25, "via_pad_dist": 0.0,
                 "edge_clearance": 0.3, "pad_clearance": None}


def _nm(mm):
    """mm as integer nanometres."""
    return int(round(float(mm) * 1e6))


def _radius_nm(s_nm, g_nm):
    """R(s) in integer nanometres: the smallest r with r*r + r >= ceil((s/g)^2) - 1."""
    if s_nm <= 0:
        return 0
    g2 = g_nm * g_nm
    need = -(-(s_nm * s_nm) // g2) - 1
    r = max(0, math.isqrt(max(need, 0)) - 1)
    while r * r + r < need:
        r += 1
    return r


def _edge_bad(r, s_nm, g_nm):
    """True if some 8-direction edge between two cells outside the disc of radius r comes
    closer than s to its centre (at an interior point; an end outside the disc is at least s
    away)."""
    lim = r * r + r
    s2, g2 = s_nm * s_nm, g_nm * g_nm
    reach = s_nm // g_nm + 2
    for a in range(-reach, reach + 1):
        for b in range(-reach, reach + 1):
            if a * a + b * b <= lim:
                continue
            for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
                c, d = a + dx, b + dy
                if c * c + d * d <= lim:
                    continue
                if a * dx + b * dy >= 0 or c * dx + d * dy <= 0:
                    continue                # the closest point is an end
                cross = a * d - b * c
                if cross * cross * g2 < s2 * (dx * dx + dy * dy):
                    return True
    return False


_radius_cache = {}


def clearance_radius(s, cell, edge_safe=False):
    """Claim radius in cells for a centre-line distance s mm on a grid of cell mm.

    R(s) is the smallest r with r*r + r >= ceil((s / cell)^2) - 1, computed in integer
    nanometres: the disc claims every cell whose centre is closer than s.  edge_safe:
    r is then raised until every 8-direction edge between adjacent cells that comes
    closer than s to the centre has an end inside the disc, so that no track step between
    two free cells passes within s."""
    key = (_nm(s), _nm(cell), bool(edge_safe))
    r = _radius_cache.get(key)
    if r is None:
        s_nm, g_nm = key[0], key[1]
        if g_nm <= 0:
            raise ValueError("cell %r: must be > 0" % (cell,))
        r = _radius_nm(s_nm, g_nm)
        if edge_safe and s_nm > 0:
            while _edge_bad(r, s_nm, g_nm):
                r += 1
        if r > 255:
            raise ValueError("clearance %.4g mm is %d cells: more than the 255 the C core "
                             "allows" % (s, r))
        _radius_cache[key] = r
    return r


def _ceil_sqrt(n):
    """The smallest integer q with q * q >= n (n >= 0)."""
    q = math.isqrt(n)
    return q if q * q == n else q + 1


def _disc_overshoot_nm(rho, s_nm, g_nm):
    """How far (nm, rounded up) a cell centre of the disc of radius rho cells (the cells
    with dx*dx + dy*dy <= rho*rho + rho) can lie beyond the circle of radius s_nm around
    the disc's centre: the cut a disc makes reaches no further past the true one."""
    n = rho * rho + rho
    while n > 0 and not any(math.isqrt(n - a * a) ** 2 == n - a * a
                            for a in range(math.isqrt(n) + 1)):
        n -= 1                              # the largest sum of two squares <= rho^2 + rho
    return max(0, _ceil_sqrt(n * g_nm * g_nm) - s_nm)


def neck_levels(min_neck, cell, discs=(), slack=0.0):
    """(lo2, hi2): the levels of the neck test of a plane, squared distances in cells (README
    "The neck test"); (0, 0) without one (min_neck 0).  discs: the [(rho cells, s mm)] cut
    discs of the plane (each clears the cells within rho of a cell, standing for a circle of
    s mm around its centre); slack: mm another cut may reach past the copper it stands for (a
    fixed via is cut at max(w / 2 + clearance, antipad)).  With s = min_neck / 2, e the
    largest disc overshoot (_disc_overshoot_nm) or slack and G the cell, every piece of the
    copper shrunk by s keeps the cells at distance >= s - e - G / sqrt(2) (lo), and the cells
    at distance >= s + sqrt(2) G + G / 2 (hi) lie in it, 4-adjacent ones joined in it.
    Integer nanometres, each rounding the safe way: lo down, hi up."""
    if min_neck <= 0:
        return 0, 0
    g = _nm(cell)
    s2 = _nm(min_neck)                      # 2 s, in nm
    e = max([_disc_overshoot_nm(rho, _nm(mm), g) for rho, mm in discs] +
            [_nm(slack) + 1 if slack > 0 else 0])
    h = _ceil_sqrt((g * g + 1) // 2)        # G / sqrt(2), up
    a = _ceil_sqrt(2 * g * g)               # sqrt(2) G, up
    lo = s2 - 2 * (e + h)                   # 2 lo
    hi = s2 + 2 * a + g                     # 2 hi
    gg = 4 * g * g
    lo2 = max(1, -(-(lo * lo) // gg)) if lo > 0 else 1
    hi2 = max(lo2, -(-(hi * hi) // gg))
    return lo2, hi2


def _class_value(name, key, v, positive=True):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or \
            not (v > 0 if positive else v >= 0):
        raise ValueError("classes[%r][%r] = %r: a number %s 0 (mm)"
                         % (name, key, v, ">" if positive else ">="))
    return float(v)


def class_table(classes, rules=None, cell=0.1, edge_safe=True, merge_levels=False):
    """The levels, radius rows and margins of a class table (README "Net classes"); what
    Router(classes=...) builds.  Returns a namespace:

      names     class names, in the order given; default: the default class
      cls       {name: {"track", "clearance", "via_dia", "drill", "fallback", "level",
                "via_level", "plane", "h_via", "rad_track" [nlev], "rad_via" [nlev],
                "rad_space" [nplanes], "pad_margin" [nlev]}}
      levels    [{"keys": [...], "track": bool, "via": bool}] (victim level k: the keys
                merged into it, ("track", h, c) / ("via", h, c, dia, drill) in mm)
      planes    [(via_dia, drill)], one no-via plane per via size
      zone      [mm]: the no-via margin around an SMD pad on each plane
      edge      [mm] per level, or None (no frame)
      rules     the rules with their defaults
      nlev, nplanes"""
    from types import SimpleNamespace
    if not isinstance(classes, dict) or not classes:
        raise ValueError("classes: a dict {name: {track, clearance, via_dia, drill, "
                         "fallback}} with at least one class")
    rules = {} if rules is None else rules
    if not isinstance(rules, dict):
        raise ValueError("rules: a dict (keys %s)" % ", ".join(RULE_DEFAULTS))
    bad = sorted(set(rules) - set(RULE_DEFAULTS))
    if bad:
        raise ValueError("rules: unknown key %s (known: %s)"
                         % (", ".join(map(repr, bad)), ", ".join(RULE_DEFAULTS)))
    ru = dict(RULE_DEFAULTS, **rules)
    for k in ("hole_clearance", "hole_to_hole", "via_pad_dist"):
        ru[k] = _class_value("rules", k, ru[k], positive=False)
    for k in ("edge_clearance", "pad_clearance"):
        if ru[k] is not None:
            ru[k] = _class_value("rules", k, ru[k], positive=False)
    G = float(cell)
    cls = {}
    for name, c in classes.items():
        if not isinstance(name, str) or not name:
            raise ValueError("classes: name %r is not a non-empty string" % (name,))
        if not isinstance(c, dict):
            raise ValueError("classes[%r]: a dict, not %r" % (name, c))
        bad = sorted(set(c) - set(_CLASS_KEYS))
        if bad:
            raise ValueError("classes[%r]: unknown key %s (known: %s)"
                             % (name, ", ".join(map(repr, bad)), ", ".join(_CLASS_KEYS)))
        missing = [k for k in _CLASS_KEYS[:4] if k not in c]
        if missing:
            raise ValueError("classes[%r]: %s missing" % (name, ", ".join(missing)))
        e = {k: _class_value(name, k, c[k]) for k in ("track", "via_dia", "drill")}
        e["clearance"] = _class_value(name, "clearance", c["clearance"], positive=False)
        if e["drill"] >= e["via_dia"]:
            raise ValueError("classes[%r]: drill %g mm is not smaller than via_dia %g mm"
                             % (name, e["drill"], e["via_dia"]))
        fb = c.get("fallback")
        if fb is not None and (fb not in classes or fb == name):
            raise ValueError("classes[%r]: fallback %r is not another class of the table"
                             % (name, fb))
        e["fallback"] = fb
        cl = e["clearance"]
        # a via as claimer or victim: its copper and its hole, as one half-width over c
        e["h_via"] = max(e["via_dia"] / 2 + cl, e["drill"] / 2 + ru["hole_clearance"]) - cl
        cls[name] = e
    names = list(classes)
    default = "Default" if "Default" in cls else names[0]
    # victim keys
    tkeys = sorted({("track", cls[n]["track"] / 2, cls[n]["clearance"]) for n in names})
    vkeys = sorted({("via", cls[n]["h_via"], cls[n]["clearance"], cls[n]["via_dia"],
                     cls[n]["drill"]) for n in names})
    planes = sorted({(cls[n]["via_dia"], cls[n]["drill"]) for n in names})
    if len(planes) > _MAXNV:
        raise ValueError("classes: %d via sizes; at most %d are supported" % (len(planes), _MAXNV))
    claimers = [(n, kind) for n in names for kind in ("track", "via")]

    def ch(n, kind):                        # claimer half-width and clearance
        c = cls[n]
        return (c["track"] / 2 if kind == "track" else c["h_via"]), c["clearance"]

    def rad(claimer, key):
        h, c = ch(*claimer)
        return clearance_radius(h + max(c, key[2]) + key[1], G, edge_safe)

    pad_c = {n: max(cls[n]["clearance"], ru["pad_clearance"] or 0.0) for n in names}

    def pad_margin(n, key):                 # pad of class n against victim key, mm (to 1 nm)
        m = max(pad_c[n], key[2]) + key[1]
        if key[0] == "via":
            m = max(m, ru["via_pad_dist"] + key[3] / 2)
        return _nm(m + G / 2) / 1e6

    def edge_margin(key):
        return _nm(ru["edge_clearance"] + (key[1] if key[0] == "track" else key[3] / 2)
                   + G / 2) / 1e6

    def sig(key):
        return (tuple(rad(cl, key) for cl in claimers),
                tuple(_nm(pad_margin(n, key)) for n in names),
                None if ru["edge_clearance"] is None else _nm(edge_margin(key)))
    groups = []                             # [[key, ...]] in level order
    if merge_levels:
        top = tkeys[-1]
        for k in tkeys:
            groups.append([k] + (vkeys if k == top else []))
    else:
        by_sig = {}
        for k in tkeys + vkeys:
            s = sig(k)
            if s in by_sig:
                by_sig[s].append(k)
            else:
                by_sig[s] = [k]
                groups.append(by_sig[s])
    if len(groups) > _MAXLEV:
        raise ValueError("classes: the table needs %d victim levels (%d track widths and "
                         "clearances, %d via sizes, after merging identical ones); at most "
                         "%d are supported" % (len(groups), len(tkeys), len(vkeys), _MAXLEV))
    if len(groups) == 1:
        groups.append(list(groups[0]))      # the C core needs two levels
    level_of = {k: v for v, g in enumerate(groups) for k in g}
    nlev = len(groups)
    for n in names:
        c = cls[n]
        c["level"] = level_of[("track", c["track"] / 2, c["clearance"])]
        c["via_level"] = level_of[("via", c["h_via"], c["clearance"], c["via_dia"], c["drill"])]
        c["plane"] = planes.index((c["via_dia"], c["drill"]))
        c["rad_track"] = [max(rad((n, "track"), k) for k in g) for g in groups]
        c["rad_via"] = [max(rad((n, "via"), k) for k in g) for g in groups]
        c["rad_space"] = [clearance_radius(c["drill"] / 2 + ru["hole_to_hole"] + d / 2, G)
                          for _, d in planes]
        c["pad_margin"] = [max(pad_margin(n, k) for k in g) for g in groups]
    levels = [{"keys": list(g), "track": any(k[0] == "track" for k in g),
               "via": any(k[0] == "via" for k in g)} for g in groups]
    zone = [_nm(max(dia / 2, d / 2 + ru["hole_clearance"])) / 1e6 for dia, d in planes]
    edge = None if ru["edge_clearance"] is None else \
        [max(edge_margin(k) for k in g) for g in groups]
    return SimpleNamespace(names=names, default=default, cls=cls, levels=levels, planes=planes,
                           zone=zone, edge=edge, rules=ru, nlev=nlev, nplanes=len(planes),
                           edge_safe=bool(edge_safe), merge_levels=bool(merge_levels))


# -- fixed copper geometry (README "Fixed copper"): exact, in integer nanometres -------------
def _pt_seg_d2(px, py, ax, ay, bx, by):
    """(num, den): the squared distance from point p to segment ab, num / den exactly."""
    dx, dy = bx - ax, by - ay
    qx, qy = px - ax, py - ay
    L = dx * dx + dy * dy
    t = qx * dx + qy * dy
    if L == 0 or t <= 0:
        return qx * qx + qy * qy, 1
    if t >= L:
        ex, ey = px - bx, py - by
        return ex * ex + ey * ey, 1
    c = qx * dy - qy * dx
    return c * c, L


def _orient(ax, ay, bx, by, cx, cy):
    v = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    return (v > 0) - (v < 0)


def _seg_seg_d2(a, b, c, d):
    """(num, den): the squared distance between segments ab and cd (points (x, y) in nm)."""
    if _orient(*a, *b, *c) * _orient(*a, *b, *d) < 0 and \
            _orient(*c, *d, *a) * _orient(*c, *d, *b) < 0:
        return 0, 1                         # they cross
    best = None
    for p, q, r in ((a, c, d), (b, c, d), (c, a, b), (d, a, b)):
        n, m = _pt_seg_d2(p[0], p[1], q[0], q[1], r[0], r[1])
        if best is None or n * best[1] < best[0] * m:
            best = (n, m)
    return best


def fixed_cells(a, b, dists, gn, nx, ny, edge_safe=False):
    """The cells a fixed piece claims: {s: sorted cell indices} for each distance s (nm) in
    dists.  a, b: the ends of the centre line (nm; a == b for a via), gn: the cell size (nm).
    A cell (centre (i * gn, j * gn)) is claimed for s if its centre is closer than s to the
    centre line; with edge_safe, so are both ends of every 8-direction edge between two cells
    not claimed so that comes closer than s (a step between them would pass too close).
    Cells outside the nx x ny grid are left out."""
    out = {}
    if not dists:
        return out
    smax = max(dists)
    ax, ay = a
    bx, by = b
    i0 = max(0, (min(ax, bx) - smax) // gn - 2)
    i1 = min(nx - 1, -((-(max(ax, bx) + smax)) // gn) + 2)
    j0 = max(0, (min(ay, by) - smax) // gn - 2)
    j1 = min(ny - 1, -((-(max(ay, by) + smax)) // gn) + 2)
    d2 = {}
    for j in range(j0, j1 + 1):
        y = j * gn
        for i in range(i0, i1 + 1):
            d2[(i, j)] = _pt_seg_d2(i * gn, y, ax, ay, bx, by)
    for s in sorted(set(dists)):
        s2 = s * s
        inside = {c for c, (n, m) in d2.items() if n < s2 * m}
        if edge_safe and s > 0:
            reach = (s + gn) * (s + gn)     # an edge can come closer than s only if an end is
            add = set()                     # within s + gn * sqrt(2) / 2 < s + gn
            for (i, j), (n, m) in d2.items():
                if (i, j) in inside or n >= reach * m:
                    continue
                for di, dj in ((1, 0), (0, 1), (1, 1), (1, -1)):
                    c2 = (i + di, j + dj)
                    if c2 not in d2 or c2 in inside:
                        continue
                    p, q = (i * gn, j * gn), (c2[0] * gn, c2[1] * gn)
                    en, em = _seg_seg_d2(p, q, a, b)
                    if en < s2 * em:
                        add.add((i, j))
                        add.add(c2)
            inside |= add
        out[s] = sorted(j * nx + i for i, j in inside)
    return out


def centre_cells(a, b, gn, nx, ny):
    """The centre-line cells of a fixed piece: every cell (in the nx x ny grid) whose closed
    square (centre (i * gn, j * gn), side gn) the centre line ab (nm) meets, sorted."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    span = abs(dx) + abs(dy)
    out = []
    for j in range(max(0, (min(ay, by) * 2 - gn) // (2 * gn)),
                   min(ny - 1, -((-(max(ay, by) * 2 + gn)) // (2 * gn))) + 1):
        cy = j * gn
        if 2 * max(ay, by) < 2 * cy - gn or 2 * min(ay, by) > 2 * cy + gn:
            continue
        for i in range(max(0, (min(ax, bx) * 2 - gn) // (2 * gn)),
                       min(nx - 1, -((-(max(ax, bx) * 2 + gn)) // (2 * gn))) + 1):
            cx = i * gn
            if 2 * max(ax, bx) < 2 * cx - gn or 2 * min(ax, bx) > 2 * cx + gn:
                continue
            # the box's corners are not all on one side of the line (2x to stay integer)
            if 2 * abs(dx * (cy - ay) - dy * (cx - ax)) <= span * gn:
                out.append(j * nx + i)
    return out


def _project(px, py, ax, ay, bx, by):
    """The point of segment ab (nm) nearest p, in mm rounded to the nanometre."""
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return round((ax + t * dx) / 1e6, 6), round((ay + t * dy) / 1e6, 6)


class Router:
    """Grid router, two layers by default (2 to 8 with layers=).  See README.md for the
    full API."""

    BLOCK = BLOCK

    def __init__(self, nx, ny, cell=0.1, strict=False, dirs=None, wrong_way=None,
                 diagonal=None, step=None, turn=None, bend_45=12, bend_90=40, via_cost=250,
                 rip_cost=150, max_rips=400, heuristic=None, track=0.20, track_wide=0.50,
                 r_track=(3, 5), r_wide=(5, 7), r_via=(5, 7), r_via_space=8,
                 pad_clear=(0.30, 0.50), pad_novia=0.60 / 2 + 0.1,
                 edge_margin=(0.3 + 0.15, 0.3 + 0.35), layers=None, layer_cost=None,
                 classes=None, rules=None, merge_levels=False, edge_safe=None, link_retries=4):
        L = self._L = _load()
        self.NX, self.NY = int(nx), int(ny)
        self.NC = self.NX * self.NY
        self.G = cell
        self.strict = strict
        self.DIRS = list(dirs) if dirs is not None else make_dirs(strict)
        if wrong_way is None:
            wrong_way = 3.0 if strict else 1.6
        if diagonal is None:
            diagonal = 1.0 if strict else 1.2
        # classes given: class mode (README "Net classes"): the class table sets the levels,
        # radii and margins, and the router is the general one
        ct = self._ct = None
        if classes is not None:
            ct = self._ct = class_table(classes, rules, cell,
                                        True if edge_safe is None else bool(edge_safe),
                                        bool(merge_levels))
        elif rules is not None or merge_levels or edge_safe is not None:
            raise ValueError("rules, merge_levels and edge_safe need a class table (classes=)")
        # layers=None and layer_cost=None: the 2-layer router of the reference (rt_new,
        # rt_search).  Either given: the general router (rt_new_ml, every search through
        # rt_search_ml).
        ml = layers is not None or layer_cost is not None or ct is not None
        if ml:
            names, prefer, ww, dg, modes, extras = _layer_specs(
                [{}, {}] if layers is None else layers, wrong_way, diagonal)
            nl = len(names)
            self.STEP = [list(s) for s in step] if step is not None else \
                make_step(self.DIRS, ww, dg, prefer)
        else:
            names, modes, nl, extras = ["F.Cu", "B.Cu"], ["route", "route"], 2, [{}, {}]
            self.STEP = [list(s) for s in step] if step is not None else \
                make_step(self.DIRS, wrong_way, diagonal)
        self.TURN = [list(t) for t in turn] if turn is not None else \
            make_turn(self.DIRS, bend_45, bend_90)
        self.START = len(self.DIRS)
        if heuristic is None:
            heuristic = (10, 10, 30) if strict else (10, 4, 30)
        self.heuristic = tuple(heuristic)
        self.VIA_COST, self.RIP_COST, self.MAX_RIPS = via_cost, rip_cost, max_rips
        self.TRACK, self.TRACK_PWR = track, track_wide
        self.r_track, self.r_wide, self.r_via = tuple(r_track), tuple(r_wide), tuple(r_via)
        self.r_via_space = r_via_space
        self.pad_clear, self.pad_novia = tuple(pad_clear), pad_novia
        self.NL = nl
        self.layer_names = list(names)      # KiCad copper layer name of each router layer
        self.layer_modes = list(modes)      # "route", "links" (searched as route) or "none"
        self.layer_cost = _layer_cost(layer_cost, nl, via_cost) if ml else \
            [[via_cost] * 2 for _ in range(2)]

        nd = len(self.DIRS)
        if len(self.TURN) != nd + 1 or any(len(t) != nd for t in self.TURN):
            raise ValueError("turn must have len(dirs) + 1 rows of len(dirs)")
        if len(self.STEP) != nl or any(len(s) != nd for s in self.STEP):
            raise ValueError("step must have %d rows of len(dirs)" % nl)
        I = ctypes.c_int32 * nd
        dx = I(*[d[0] for d in self.DIRS])
        dy = I(*[d[1] for d in self.DIRS])
        st = (ctypes.c_int32 * (nl * nd))(*[c for row in self.STEP for c in row])
        tu = (ctypes.c_int32 * ((nd + 1) * nd))(
            *[-1 if t is None else int(t) for row in self.TURN for t in row])
        hmax, hmin, hoff = self.heuristic
        nlev = ct.nlev if ct is not None else 2
        if ml:
            lc = (ctypes.c_int32 * (nl * nl))(*[c for row in self.layer_cost for c in row])
            md = (ctypes.c_int32 * nl)(*[_MODES[m] for m in modes])
            self._r = L.rt_new_ml(self.NX, self.NY, nd, dx, dy, nl, nlev, st, tu, lc, md,
                                  rip_cost, hmax, hmin, hoff)
            if not self._r:
                raise RouterError("rt_new_ml failed (bad size or out of memory)")
            # a per-net / per-search via cost replaces via_cost and keeps each pair's extra
            _check(L.rt_set_via_base(self._r, _cost(via_cost, "via_cost")))
            if ct is not None and ct.nplanes > 1:
                rc = L.rt_set_novia_planes(self._r, ct.nplanes)
                if rc < 0:
                    L.rt_free(self._r)
                    self._r = None
                    raise RouterError("%d no-via planes (one per via size) on a %d x %d grid "
                                      "with %d layers and %d levels: %s"
                                      % (ct.nplanes, self.NX, self.NY, nl, nlev,
                                         "too many cells" if rc == -1 else "out of memory"))
        else:
            self._r = L.rt_new(self.NX, self.NY, nd, dx, dy, st, tu, via_cost, rip_cost,
                               hmax, hmin, hoff)
            if not self._r:
                raise RouterError("rt_new failed (bad size or out of memory)")
        G32 = ctypes.c_int32 * self.NC
        U8 = ctypes.c_uint8 * self.NC
        # live views onto the C grids: r.T[layer][idx], r.W[layer][idx], r.novia[idx]
        self._grid = [[G32.from_address(L.rt_grid(self._r, lev, k)) for k in range(nl)]
                      for lev in range(nlev)]                                   # [level][layer]
        self._hard = [[G32.from_address(L.rt_hard(self._r, lev, k)) for k in range(nl)]
                      for lev in range(nlev)]
        self.T, self.W = self._grid[0], self._grid[1]
        self.hardT, self.hardW = self._hard[0], self._hard[1]
        self.novia = U8.from_address(L.rt_novia(self._r))
        self.hard_novia = U8.from_address(L.rt_hard_novia(self._r))
        # the no-via planes (class mode: one per via size; plane 0 is novia)
        nnv = ct.nplanes if ct is not None else 1
        self.novia_planes = [self.novia] + [U8.from_address(L.rt_novia_plane(self._r, s))
                                            for s in range(1, nnv)]
        self.hard_novia_planes = [self.hard_novia] + [
            U8.from_address(L.rt_hard_novia_plane(self._r, s)) for s in range(1, nnv)]
        self._nl, self._nlev = nl, nlev
        # every search() through rt_search_ml (the general search): always for the general
        # router; for the 2-layer one only in tests (GRIDROUTER_FORCE_ML=1, see README)
        self._ml = ml
        self._force_ml = ml or os.environ.get("GRIDROUTER_FORCE_ML") == "1"
        self._init_state()
        if ct is not None:
            self._class_constants()
            self._edge_frame(ct.edge, range(nl))
        else:
            self._edge_frame(edge_margin, range(nl))
        if isinstance(link_retries, bool) or not isinstance(link_retries, int) or \
                not 0 <= link_retries <= 1000:
            raise ValueError("link_retries %r: a whole number from 0 to 1000" % (link_retries,))
        if any(extras):
            self._links_setup(extras, link_retries)

    def _class_constants(self):
        """Class mode: the 2-level constants (TRACK, r_track, pad_clear, ...) from the default
        class, for the reports and the trace RUN chunk (the class table holds the rest)."""
        ct = self._ct
        d = ct.cls[ct.default]
        wide = max(ct.names, key=lambda n: (ct.cls[n]["track"], n))
        self.TRACK, self.TRACK_PWR = d["track"], ct.cls[wide]["track"]
        self.r_track = tuple(d["rad_track"][:2])
        self.r_wide = tuple(ct.cls[wide]["rad_track"][:2])
        self.r_via = tuple(d["rad_via"][:2])
        self.r_via_space = d["rad_space"][d["plane"]]
        self.pad_clear = tuple(d["pad_margin"][:2])
        self.pad_novia = ct.zone[d["plane"]]
        self._net_defaults = dict(_NET_DEFAULTS, cls=ct.default, allow_fallback=False)

    def _init_state(self):
        """The Python bookkeeping of a new router (no copper yet)."""
        self.edges = {}                     # net -> layer -> set of ((i,j),(i,j))
        self.stubs = {}                     # net -> [(layer, x0, y0, x1, y1)]
        self.vias = {}                      # net -> set of (i, j)
        self.padcell = {}                   # net -> {(layer, idx): (x, y) pad centre}
        self.width = {}
        self.failed = []
        self._ew = {}                       # net -> {(layer, edge): width}
        self.skip_joined_stubs = False      # True: no pad stub where a path ends on the net's own track
        self._sw = {}                     # (net, layer, x0, y0, x1, y1) -> width of that pad stub
        self.log = {}                       # net name -> [(net, path, wide, power)]
        self.rips = 0
        self._nrips = {}                    # net -> rip-ups its own route_net made since snapshot()
        self._rc = None                     # rip-cycle detector state (_rip_cycles); None: no rip yet
        self._snap = None
        self.last_cost = None               # cost of the last successful search
        self.last_expanded = 0              # states expanded by the last search
        self.last_status = None             # 1 found, 0 exhausted, 2 stopped at max_cost; None: error
        #                                     (3: stopped at max_expand, _search_ml only)
        # reports (additive: failed, log and rips are unchanged)
        self.failures = {}                  # (name, label) -> (reason, detail), see failure_reasons()
        self.fallbacks = []                 # (name, label, from_wide, to_wide): laid thinner than asked
        self.warnings = []                  # (kind, payload) of every warning given
        self.queue_remaining = None         # caller: int or zero-arg callable, for the warning payloads
        self._edge_m = None                 # edge frame width in cells per level (failure details)
        self._netopts = {}                  # net -> its settings (set_net), only nets not at the defaults
        self._net_defaults = _NET_DEFAULTS  # class mode: + cls, allow_fallback (_class_constants)
        self._locked = set()                # locked nets (lock); pinned in the C core after snapshot()
        self._vcls = {}                     # class mode: net -> {(i, j): class of that via}
        # links layers and planes (README "Links layers and planes"); None: the router has none,
        # and nothing below runs
        self._lk = None
        self._lkr = {}                      # net -> [(name, net, layer, length_mm, ends)] (links)
        self._pchk = 0                      # > 0 while copper already checked against the planes is laid
        self._lname = None                  # the route_net name whose copper is being laid
        self._qin = None                    # links: route_net / drop_to_plane's extras for one search
        self._sq = None                     # links: the extra query fields the last search ran with
        self._baseline = False              # links: the plane baseline was checked
        self.cut_planes = []                # links: live views of the cut planes, one per plane
        # fixed copper (README "Fixed copper"); None: the router has none, and nothing of it runs
        self._fx = None
        # reservations (README "Reservations"); None: the router has none, and nothing of them
        # runs (commit, rip and snapshot check this one attribute)
        self._rs = None

    def _edge_frame(self, edge_margin, layers):
        """BLOCK frame along the grid edge, edge_margin[level] mm wide on each level."""
        if edge_margin is not None:
            L, NX, NY = self._L, self.NX, self.NY
            ms = []
            for level, margin in enumerate(edge_margin):
                m = int(margin / self.G + 0.999)
                ms.append(m)
                for layer in layers:        # same cells as the reference: a frame m cells wide
                    for (i0, j0, i1, j1) in ((0, 0, NX - 1, m - 1), (0, NY - m, NX - 1, NY - 1),
                                             (0, 0, m - 1, NY - 1), (NX - m, 0, NX - 1, NY - 1)):
                        _check(L.rt_claim_rect(self._r, BLOCK, level, layer, i0, j0, i1, j1))
            self._edge_m = tuple(ms)

    # -- links layers and planes (README "Links layers and planes") ---------------------------
    def _links_setup(self, extras, link_retries):
        """The links layers and planes of the layers= dicts (extras[k] from _layer_specs): the
        links areas and radii and the planes' cut planes in the C core."""
        L, NX, NY, G = self._L, self.NX, self.NY, self.G
        lk = SimpleNamespace(retries=link_retries, layers=[], bits=0, link_max={}, r2={},
                             area={}, planes=[])
        for k, e in enumerate(extras):
            if "link_max" in e:             # a links layer
                area = cell_mask(e["areas"], NX, NY, G, "layers[%d] areas" % k)
                rr = e["link_max"] / G
                r2 = min(int(math.floor(rr * rr + 1e-9)), (1 << 31) - 1)
                _check(L.rt_set_links_area(self._r, k, area, r2))
                lk.layers.append(k)
                lk.bits |= 1 << k
                lk.link_max[k], lk.r2[k], lk.area[k] = e["link_max"], r2, area
            if "plane_net" in e:            # a plane
                outline = cell_mask(e["outline"], NX, NY, G, "layers[%d] outline" % k)
                if e["keepout"] is not None:
                    ko = cell_mask(e["keepout"], NX, NY, G, "layers[%d] keepout" % k)
                    outline = bytes(1 if a and not b else 0 for a, b in zip(outline, ko))
                pl = dict(layer=k, net=e["plane_net"], p=len(lk.planes), outline=outline,
                          min_neck=e["min_neck"], clearance=e["clearance"],
                          antipad=e["antipad"])
                self._plane_radii(pl)
                # the neck test's levels (README "The neck test"), from the cut discs
                pl["neck_lo2"], pl["neck_hi2"] = neck_levels(e["min_neck"], G, pl["discs"],
                                                             pl["slack"])
                lk.planes.append(pl)
        if lk.planes:
            _check(L.rt_set_cut_planes(self._r, len(lk.planes)))
            U8 = ctypes.c_uint8 * self.NC
            for pl in lk.planes:
                _check(L.rt_set_plane(self._r, pl["p"], pl["outline"], pl["neck_lo2"],
                                      pl["neck_hi2"]))
            self.cut_planes = [U8.from_address(L.rt_cut_plane(self._r, pl["p"]))
                               for pl in lk.planes]
        self._lk = lk
        if lk.bits:
            self._net_defaults = dict(self._net_defaults, use_links=True)

    def _plane_radii(self, pl):
        """The cut radii (cells) and pad margin (mm) of plane pl: "track" per class (by wide
        without classes), "via" per class (None without), "pad" per class (None without)."""
        G, ct = self.G, self._ct
        ap = pl["antipad"]
        if ct is None:
            if isinstance(ap, dict):
                raise ValueError("layers[%d]: antipad {class: mm} needs a class table (classes=)"
                                 % pl["layer"])
            c = _LEGACY_PLANE_CLEARANCE if pl["clearance"] is None else pl["clearance"]
            a = (self.pad_novia - 0.1) + c if ap is None else ap     # VIA_DIA / 2 + clearance
            pl["track"] = {False: clearance_radius(self.TRACK / 2 + c, G),
                           True: clearance_radius(self.TRACK_PWR / 2 + c, G)}
            pl["via"] = {None: clearance_radius(a, G)}
            pl["pad"] = {None: c}
            pl["antipad_mm"] = {None: a}
            pl["discs"] = [(pl["track"][False], self.TRACK / 2 + c),
                           (pl["track"][True], self.TRACK_PWR / 2 + c), (pl["via"][None], a)]
            # a fixed via is cut at max(w / 2 + clearance, antipad) (_lay_fixed)
            pl["slack"] = max(0.0, (self.pad_novia - 0.1) + c - a)
            return
        if isinstance(ap, dict):
            bad = sorted(set(ap) - set(ct.names))
            if bad:
                raise ValueError("layers[%d]: antipad: %s not a class of the table"
                                 % (pl["layer"], ", ".join(map(repr, bad))))
        pl["track"], pl["via"], pl["pad"], pl["antipad_mm"] = {}, {}, {}, {}
        pl["discs"] = []                    # (radius cells, mm) of each cut disc kind
        pl["slack"] = 0.0                   # a fixed via: max(w / 2 + cl, antipad, hole)
        for n in ct.names:
            c = ct.cls[n]
            cl = max(c["clearance"], pl["clearance"] or 0.0)
            if isinstance(ap, dict) and n in ap:
                a = ap[n]
            elif isinstance(ap, (int, float)):
                a = ap
            else:
                a = max(c["via_dia"] / 2 + cl, c["drill"] / 2 + ct.rules["hole_clearance"])
            pl["track"][n] = clearance_radius(c["track"] / 2 + cl, G)
            pl["via"][n] = clearance_radius(a, G)
            pl["pad"][n] = cl
            pl["antipad_mm"][n] = a
            pl["discs"] += [(pl["track"][n], c["track"] / 2 + cl), (pl["via"][n], a)]
            pl["slack"] = max(pl["slack"], c["via_dia"] / 2 + cl - a,
                              c["drill"] / 2 + ct.rules["hole_clearance"] - a)

    def _cut_track_r(self, pl, kc, wide):
        return pl["track"][kc] if self._ct is not None else pl["track"][bool(wide)]

    def _cut_via_r(self, pl, kc):
        return pl["via"][kc] if self._ct is not None else pl["via"][None]

    def _cut_pad(self, net, layers, x0, y0, x1, y1, power):
        """add_pad: the pad cuts each plane on its layers of another net."""
        G, NX, NY = self.G, self.NX, self.NY
        for pl in self._lk.planes:
            if pl["net"] == net or pl["layer"] not in layers:
                continue
            d = pl["pad"][self._class_of(net) if self._ct is not None else None] + G * power
            i0 = max(0, int((x0 - d) / G - 1e-6) + (1 if x0 - d > 0 else 0))
            j0 = max(0, int((y0 - d) / G - 1e-6) + (1 if y0 - d > 0 else 0))
            i1 = min(NX - 1, int((x1 + d) / G + 1e-6))
            j1 = min(NY - 1, int((y1 + d) / G + 1e-6))
            _check(self._L.rt_cut_rect(self._r, pl["p"], i0, j0, i1, j1))

    def _cut_path(self, net, ptr, n, kc, wide, power):
        """commit: the path's cells cut each plane of another net on its layer."""
        for pl in self._lk.planes:
            if pl["net"] != net:
                _check(self._L.rt_cut_path(self._r, net, pl["p"], pl["layer"], ptr, n,
                                           self._cut_track_r(pl, kc, wide) + int(power)))

    def _cut_via(self, net, i, j, power, kc):
        """add_via: the via cuts every plane of another net (its antipad)."""
        for pl in self._lk.planes:
            if pl["net"] != net:
                _check(self._L.rt_cut_disc(self._r, net, pl["p"], i, j,
                                           self._cut_via_r(pl, kc) + int(power)))

    def _link_runs(self, path):
        """[(layer, cells, length_mm)]: the runs of path on links layers (consecutive cells on
        one links layer), in path order."""
        lk, NX, G = self._lk, self.NX, self.G
        runs, cur = [], None
        prev = None
        for c in path:
            if c[0] in lk.link_max:
                if cur is not None and prev[0] == c[0]:
                    a, b = prev[1], c[1]
                    cur[1].append(c)
                    cur[2] += G * math.hypot(a % NX - b % NX, a // NX - b // NX)
                else:
                    cur = [c[0], [c], 0.0]
                    runs.append(cur)
            else:
                cur = None
            prev = c
        return [tuple(r) for r in runs]

    def _record_links(self, net, path):
        """commit: each run of 2 or more cells on a links layer goes into links."""
        NX = self.NX
        for layer, cells, length in self._link_runs(path):
            if len(cells) > 1:
                a, b = cells[0][1], cells[-1][1]
                self._lkr.setdefault(net, []).append(
                    (self._lname, net, layer, round(length, 6), ((a % NX, a // NX),
                                                                (b % NX, b // NX))))

    @property
    def links(self):
        """[(name, net, layer, length_mm, ends)]: every run of a links layer laid (and not
        ripped), per net in the order laid; name: the route_net name (None: laid by a caller's
        commit); ends: its two end cells (i, j)."""
        return [x for runs in self._lkr.values() for x in runs]

    def _plane_test(self, pl, idx, rad, base=0):
        """(split, [raw now, eroded now, raw with, eroded with]) of plane pl with discs of
        radius rad[k] around cell idx[k] cleared (rt_plane_split); the first base discs are
        cleared from "now" too (copper accepted but not laid yet)."""
        n = len(idx)
        ia = array.array("i", idx)
        ra = array.array("i", rad)
        out = (ctypes.c_int32 * 4)()
        rc = _check(self._L.rt_plane_split(self._r, pl["p"], ia.buffer_info()[0] if n else None,
                                           ra.buffer_info()[0] if n else None, n, base, out))
        return rc == 1, list(out)

    def _pieces_text(self, pl, out):
        text = "pieces %d -> %d" % (out[0], out[2])
        if pl["neck_hi2"]:
            text += ", %d -> %d at the %g mm neck test" % (out[1], out[3], pl["min_neck"])
        return text

    def _new_vias(self, net, path, end_via):
        """Cell indices of the vias laying path would add (layer changes, end_via), in order."""
        NX = self.NX
        have = self.vias.get(net, ())
        out = []
        for k in range(1, len(path)):
            if path[k][0] != path[k - 1][0]:
                idx = path[k][1]
                if (idx % NX, idx // NX) not in have and idx not in out:
                    out.append(idx)
        if end_via and path:
            idx = path[-1][1]
            if (idx % NX, idx // NX) not in have and idx not in out:
                out.append(idx)
        return out

    def _plane_cands(self, pl, path, kc, wide, power):
        """(path cells on pl's layer, their cut radius, a via's cut radius) of a path of
        class kc / wide and power against plane pl."""
        on = [c for c in path if c[0] == pl["layer"]]
        return on, self._cut_track_r(pl, kc, wide) + int(power), \
            self._cut_via_r(pl, kc) + int(power)

    def _plane_refusal(self, net, path, end_via, kc, wide, power):
        """None if path (of net, at class kc / wide, power) may be laid; else (reason,
        detail, banned cells [(layer, idx)], banned via cells [idx]): a link run longer than
        its layer's link_max ("link_too_long"), or a link run ("link_split") or a via
        ("via_split") that would split a plane of another net (rt_plane_split).  A refused
        via bans the via cells within its cut radius (its antipad) of it."""
        lk, NX = self._lk, self.NX
        runs = self._link_runs(path) if lk.bits else []
        for layer, cells, length in runs:
            if length > lk.link_max[layer] + 1e-9:
                return ("link_too_long", "a link on %s of %.2f mm, more than link_max %g mm"
                        % (self.layer_names[layer], length, lk.link_max[layer]), cells, ())
        if not lk.planes:
            return None
        vias = self._new_vias(net, path, end_via)
        for pl in lk.planes:
            if pl["net"] == net:
                continue
            on, rt, rv = self._plane_cands(pl, path, kc, wide, power)
            if not on and not vias:
                continue
            split, out = self._plane_test(pl, [i for _, i in on] + vias,
                                          [rt] * len(on) + [rv] * len(vias))
            if not split:
                continue
            where = "the plane of net %d on %s" % (pl["net"], self.layer_names[pl["layer"]])
            if on:
                pruns = [r for r in runs if r[0] == pl["layer"]] or [(pl["layer"], on, 0.0)]
                bad = [r for r in pruns
                       if self._plane_test(pl, [i for _, i in r[1]], [rt] * len(r[1]))[0]]
                if bad or not vias:
                    cells = [c for r in (bad or pruns) for c in r[1]]
                    return ("link_split", "a link on %s would split %s (%s)"
                            % (self.layer_names[pl["layer"]], where,
                               self._pieces_text(pl, out)), cells, ())
            one = [v for v in vias if self._plane_test(pl, [v], [rv])[0]]
            vb = one[:1] or vias
            # no via where its antipad would cover a refused via's centre: the cells around
            # it split the plane just as well, and one ban per cell would take many searches
            NY = self.NY
            near = sorted({(j + dy) * NX + i + dx for v in vb for i, j in ((v % NX, v // NX),)
                           for dx, dy in disc(rv) if 0 <= i + dx < NX and 0 <= j + dy < NY})
            return ("via_split", "%s at %s would split %s (%s)"
                    % ("a via" if len(vb) == 1 else "the vias",
                       ", ".join("(%d, %d)" % (v % NX, v // NX) for v in vb), where,
                       self._pieces_text(pl, out)), (), near)
        return None

    def _forced_check(self, what, net, path, vias, kc, wide, power):
        """Copper a caller lays (commit, add_via) is laid anyway; a plane it would split
        gives a plane_split warning."""
        for pl in self._lk.planes:
            if pl["net"] == net:
                continue
            on, rt, rv = self._plane_cands(pl, path, kc, wide, power)
            if not on and not vias:
                continue
            split, out = self._plane_test(pl, [i for _, i in on] + vias,
                                          [rt] * len(on) + [rv] * len(vias))
            if split:
                self._warn("plane_split", {"what": what, "net": net,
                                           "layer": self.layer_names[pl["layer"]],
                                           "plane_net": pl["net"], "raw": (out[0], out[2]),
                                           "eroded": (out[1], out[3])})

    def plane_pieces(self):
        """[(layer, plane_net, raw, eroded)]: the piece count of each plane now, raw and after
        its neck test (README "Links layers and planes"); [] without planes."""
        if self._lk is None:
            return []
        out = []
        for pl in self._lk.planes:
            _, c = self._plane_test(pl, [], [])
            out.append((pl["layer"], pl["net"], c[0], c[1]))
        return out

    def _plane_baseline(self):
        """Once, at the first route_net or drop_to_plane: a plane already in more than one
        piece (raw or after the neck test) gives a plane_baseline warning."""
        self._baseline = True
        for layer, net, raw, er in self.plane_pieces():
            if raw > 1 or er > 1:
                pl = self._lk.planes[[q["layer"] for q in self._lk.planes].index(layer)]
                self._warn("plane_baseline", {"layer": self.layer_names[layer], "net": net,
                                              "raw": raw, "eroded": er,
                                              "min_neck": pl["min_neck"]})

    def _search_links(self, net, sa, ta, qin, lev, vlev, has_goal, gi, gj, has_max, mc,
                      via_goal, relax, nv, vc, plane):
        """search() on a router with links layers or planes: the layer mask (no links layers
        for a use_links=False net or a route_net search with links masked out), the links
        masks' seeds (route_net: its target and source pads; else every source and target
        cell), and route_net / drop_to_plane's bans."""
        lk, NC = self._lk, self.NC
        mask = (1 << self._nl) - 1
        s = self._netopts.get(net) if self._netopts else None
        if (s is not None and not s.get("use_links", True)) or (qin and qin.get("no_links")):
            mask &= ~lk.bits
        lm = lk.bits & mask
        ban = vban = seed = _NOCELLS
        if qin:
            if qin.get("ban"):
                ban = array.array("i", sorted(l * NC + i for l, i in qin["ban"]))
            if qin.get("vban"):
                vban = array.array("i", sorted(qin["vban"]))
        if lm:
            if qin and qin.get("seed") is not None:
                seed = array.array("i", sorted(qin["seed"]))
            else:
                seed = array.array("i", sorted({c % NC for c in sa} | {c % NC for c in ta}))
        self._sq = {"layer_mask": mask, "ban": ban, "vban": vban, "links_mask": lm,
                    "seed": seed}
        return self._run_ml(net, sa, ta, ban, lev, vlev, has_goal, gi, gj, has_max, mc, 0,
                            via_goal, relax, nv, vc, mask, plane, lm, seed, vban)

    @classmethod
    def _new_ml(cls, nx, ny, nl, nlev, cell=0.1, strict=False, dirs=None, step=None, turn=None,
                bend_45=12, bend_90=40, layer_cost=250, mode=None, rip_cost=150, max_rips=400,
                heuristic=None, edge_margin=None, via_base=None):
        """Private, for tests until the N-layer API exists: a router with nl layers and nlev
        levels on rt_new_ml.  step: nl rows (default: even layers along x, odd along y, with
        the default wrong-way and diagonal factors); layer_cost: one number for every layer
        change or an nl x nl matrix [from][to]; mode: nl of "route", "links", "none";
        edge_margin: None or one margin in mm per level; via_base: the base via cost a
        query's via_cost replaces (rt_set_via_base; None: the C default layer_cost[0][1]).
        Grids: _grid[level][layer], _hard[level][layer], novia, hard_novia (T / W / hardT /
        hardW are levels 0 and 1).
        Every search() goes through rt_search_ml; use the _ml helpers to claim all levels."""
        self = cls.__new__(cls)
        L = self._L = _load()
        self.NX, self.NY = int(nx), int(ny)
        self.NC = self.NX * self.NY
        self.G = cell
        self.strict = strict
        self.DIRS = list(dirs) if dirs is not None else make_dirs(strict)
        nd = len(self.DIRS)
        if step is None:
            rows = make_step(self.DIRS, 3.0 if strict else 1.6, 1.0 if strict else 1.2)
            step = [rows[l % 2] for l in range(nl)]
        self.STEP = [list(s) for s in step]
        self.TURN = [list(t) for t in turn] if turn is not None else \
            make_turn(self.DIRS, bend_45, bend_90)
        self.START = nd
        if heuristic is None:
            heuristic = (10, 10, 30) if strict else (10, 4, 30)
        self.heuristic = tuple(heuristic)
        if isinstance(layer_cost, int):
            layer_cost = [[layer_cost] * nl for _ in range(nl)]
        self._layer_cost = [list(row) for row in layer_cost]
        self._mode = []
        for m in (mode if mode is not None else ["route"] * nl):
            if isinstance(m, str) and m not in _MODES:
                raise ValueError("layer mode %r: not one of %s" % (m, ", ".join(_MODES)))
            self._mode.append(_MODES.get(m, m))
        self.VIA_COST, self.RIP_COST, self.MAX_RIPS = None, rip_cost, max_rips
        if len(self.TURN) != nd + 1 or any(len(t) != nd for t in self.TURN):
            raise ValueError("turn must have len(dirs) + 1 rows of len(dirs)")
        if len(self.STEP) != nl or any(len(s) != nd for s in self.STEP):
            raise ValueError("step must have nl rows of len(dirs)")
        if len(self._layer_cost) != nl or any(len(c) != nl for c in self._layer_cost):
            raise ValueError("layer_cost must be nl rows of nl")
        if len(self._mode) != nl:
            raise ValueError("mode must have nl entries")
        I = ctypes.c_int32 * nd
        dx = I(*[d[0] for d in self.DIRS])
        dy = I(*[d[1] for d in self.DIRS])
        st = (ctypes.c_int32 * (nl * nd))(*[c for row in self.STEP for c in row])
        tu = (ctypes.c_int32 * ((nd + 1) * nd))(
            *[-1 if t is None else int(t) for row in self.TURN for t in row])
        lc = (ctypes.c_int32 * (nl * nl))(*[c for row in self._layer_cost for c in row])
        md = (ctypes.c_int32 * nl)(*self._mode)
        hmax, hmin, hoff = self.heuristic
        self._r = L.rt_new_ml(self.NX, self.NY, nd, dx, dy, nl, nlev, st, tu, lc, md, rip_cost,
                              hmax, hmin, hoff)
        if not self._r:
            raise RouterError("rt_new_ml failed (bad argument, size or out of memory)")
        if via_base is not None:
            _check(L.rt_set_via_base(self._r, via_base))
            self.VIA_COST = via_base
        self._nl, self._nlev = nl, nlev
        self.NL, self._ml = nl, True
        self.layer_names = default_layer_names(nl)
        self.layer_modes = [{v: k for k, v in _MODES.items()}[m] for m in self._mode]
        self.layer_cost = self._layer_cost
        G32 = ctypes.c_int32 * self.NC
        self._grid = [[G32.from_address(L.rt_grid(self._r, lev, k)) for k in range(nl)]
                      for lev in range(nlev)]
        self._hard = [[G32.from_address(L.rt_hard(self._r, lev, k)) for k in range(nl)]
                      for lev in range(nlev)]
        self.T, self.W = self._grid[0], self._grid[1]
        self.hardT, self.hardW = self._hard[0], self._hard[1]
        self.novia = (ctypes.c_uint8 * self.NC).from_address(L.rt_novia(self._r))
        self.hard_novia = (ctypes.c_uint8 * self.NC).from_address(L.rt_hard_novia(self._r))
        self.novia_planes, self.hard_novia_planes = [self.novia], [self.hard_novia]
        self._ct = None
        self._force_ml = True
        self.TRACK, self.TRACK_PWR = 0.20, 0.50
        self.r_track, self.r_wide, self.r_via, self.r_via_space = (3, 5), (5, 7), (5, 7), 8
        self.pad_clear, self.pad_novia = (0.30, 0.50), 0.60 / 2 + 0.1
        self._init_state()
        self._edge_frame(edge_margin, range(nl))
        return self

    def _radii(self, rad):
        if len(rad) != self._nlev:
            raise ValueError("one radius per level (%d) needed" % self._nlev)
        return (ctypes.c_int32 * self._nlev)(*[int(x) for x in rad])

    def _claim_disc_ml(self, net, layer, i, j, rad):
        """Private (tests): disc claim on every level, radius rad[level]."""
        _check(self._L.rt_claim_disc_ml(self._r, net, layer, i, j, self._radii(rad)))

    def _claim_path_ml(self, net, path, rad):
        """Private (tests): disc claims along path [(layer, idx)] on every level."""
        a, p = _cells(path, self.NC)
        _check(self._L.rt_claim_path_ml(self._r, net, p, len(a), self._radii(rad)))

    def _add_via_ml(self, net, i, j, rad, r_space):
        """Private (tests): a via's claims, rad[level] on every layer, then novia r_space."""
        _check(self._L.rt_add_via_ml(self._r, net, i, j, self._radii(rad), r_space))

    def _via_ok_ml(self, idx, net, via_level):
        return _check(self._L.rt_via_ok_ml(self._r, idx, net, via_level)) == 1

    def _search_ml(self, net, sources, targets, level=0, via_level=1, goal=None, max_cost=None,
                   max_expand=0, via_goal=False, relax=False, no_via=False, via_cost=None,
                   layer_mask=None, ban=(), via_plane=0, links_mask=0, seed=(), vban=()):
        """Private (tests): rt_search_ml with every query field.  Same return value and
        last_cost / last_expanded / last_status as search(); last_status may also be 3
        (stopped after max_expand expanded states).  links_mask needs rt_set_links_area on
        each of its layers (_links_area); seed and vban are cell indices (no layer)."""
        NC = self.NC
        sa = sources if isinstance(sources, array.array) else _cells(sources, NC)[0]
        ta = targets if isinstance(targets, array.array) else _cells(targets, NC)[0]
        ba = ban if isinstance(ban, array.array) else _cells(ban, NC)[0]
        if goal:
            has_goal, gi, gj = 1, int(goal[0]), int(goal[1])
        else:
            has_goal, gi, gj = 0, 0, 0
        if max_cost is not None:
            has_max, mc = 1, int(max_cost // 1)
        else:
            has_max, mc = 0, 0
        mask = (1 << self._nl) - 1 if layer_mask is None else int(layer_mask)
        return self._run_ml(net, sa, ta, ba, level, via_level, has_goal, gi, gj, has_max, mc,
                            max_expand, via_goal, relax, no_via,
                            -1 if via_cost is None else via_cost, mask, via_plane, links_mask,
                            array.array("i", seed), array.array("i", vban))

    def _links_area(self, layer, area, r2):
        """Private (tests): rt_set_links_area (area: nc bytes or None, r2: squared radius)."""
        _check(self._L.rt_set_links_area(self._r, layer, area, int(r2)))

    def _links_mask(self, layer, seed):
        """Private (tests): rt_links_mask: the links mask (bytes) of layer for these seeds."""
        sa = array.array("i", seed)
        out = ctypes.create_string_buffer(self.NC)
        _check(self._L.rt_links_mask(self._r, layer, sa.buffer_info()[0] if sa else None,
                                     len(sa), out))
        return out.raw

    def _run_ml(self, net, sa, ta, ba, level, via_level, has_goal, gi, gj, has_max, mc,
                max_expand, via_goal, relax, no_via, via_cost, mask, via_plane=0, links_mask=0,
                seed=None, vban=None):
        q = _Query(net, level, via_level, has_goal, gi, gj, has_max, 1 if via_goal else 0,
                   1 if relax else 0, 1 if no_via else 0, via_cost, mask & 0xFFFFFFFF, mc,
                   int(max_expand), sa.buffer_info()[0] if sa else None,
                   ta.buffer_info()[0] if ta else None, ba.buffer_info()[0] if ba else None,
                   len(sa), len(ta), len(ba), via_plane)
        if links_mask or seed or vban:      # links layers (rt_query's last fields)
            q.links_mask = links_mask & 0xFFFFFFFF
            if seed:
                q.seed, q.nseed = seed.buffer_info()[0], len(seed)
            if vban:
                q.vban, q.nvban = vban.buffer_info()[0], len(vban)
        res = _Result()
        n = self._L.rt_search_ml(self._r, ctypes.byref(q), ctypes.byref(res))
        if n < 0:
            self.last_status = None
            _check(n)
        self.last_expanded = res.expanded
        self.last_status = res.status
        if n == 0:
            self.last_cost = None
            return None, False
        buf = array.array("i", bytes(4 * n))
        self._L.rt_get_path(self._r, buf.buffer_info()[0], n)
        self.last_cost = res.cost
        NC = self.NC
        return [divmod(c, NC) for c in buf], bool(res.new_via)

    @classmethod
    def for_board(cls, width_mm, height_mm, cell=0.1, **kw):
        """Grid covering a width x height board (same size rule as gen_pcb.py)."""
        return cls(int(round(width_mm / cell)) + 1, int(round(height_mm / cell)) + 1, cell, **kw)

    def __del__(self):
        r = getattr(self, "_r", None)
        if r:
            self._r = None
            self._L.rt_free(r)

    @property
    def ewidth(self):
        """Flat {(net, layer, edge): width} dict, as in the reference (a copy)."""
        return {(net, layer, e): w for net, d in self._ew.items() for (layer, e), w in d.items()}

    # -- occupancy ---------------------------------------------------------
    def claim_rect(self, net, layers, x0, y0, x1, y1, d_t, d_w):
        """Permanent claim of the cells within d_t (T) / d_w (W) of a rectangle in mm, on each
        router layer in layers.  Class mode: d_t on every track level, d_w on every via
        level (a merged level takes the larger)."""
        self._rect_levels(net, layers, x0, y0, x1, y1, self._two_levels(d_t, d_w))

    def _two_levels(self, a, b):
        """[value per level]: a and b of a 2-level call (level 0 / T, level 1 / W).  Class
        mode: a on every track level, b on every via level, the larger on a merged level."""
        if self._ct is None:
            return [a, b]
        return [max(a if lv["track"] else b, b if lv["via"] else a) for lv in self._ct.levels]

    def _class_levels_of(self, levels, what):
        """The level numbers of a 2-level call's levels (0 = T, 1 = W).  Class mode: 0 = every
        track level, 1 = every via level."""
        out = []
        for lev in levels:
            if lev not in (0, 1) or isinstance(lev, bool):
                raise ValueError("%s: level %r is not 0 (T, track levels) or 1 (W, via levels)"
                                 % (what, lev))
            if self._ct is None:
                out.append(lev)
            else:
                kind = "via" if lev else "track"
                out += [k for k, lv in enumerate(self._ct.levels) if lv[kind] and k not in out]
        return out

    def _rect_levels(self, net, layers, x0, y0, x1, y1, ds):
        """claim_rect with one margin per level (ds[level], mm)."""
        G, NX, NY = self.G, self.NX, self.NY
        for level, d in enumerate(ds):
            i0 = max(0, int((x0 - d) / G - 1e-6) + (1 if x0 - d > 0 else 0))
            j0 = max(0, int((y0 - d) / G - 1e-6) + (1 if y0 - d > 0 else 0))
            i1 = min(NX - 1, int((x1 + d) / G + 1e-6))
            j1 = min(NY - 1, int((y1 + d) / G + 1e-6))
            for layer in layers:
                _check(self._L.rt_claim_rect(self._r, net, level, layer, i0, j0, i1, j1))

    def claim_disc(self, net, layer, i, j, r_t, r_w):
        """Disc claims around cell (i, j) of one layer (any router layer): radius r_t cells
        on level 0 (T), r_w on level 1 (W).  Owned by net after snapshot().  Class mode: r_t
        on every track level, r_w on every via level (a merged level takes the larger)."""
        if self._ct is None:
            _check(self._L.rt_claim_disc(self._r, net, layer, i, j, r_t, r_w))
        else:
            _check(self._L.rt_claim_disc_ml(self._r, net, layer, i, j,
                                            self._radii(self._two_levels(r_t, r_w))))

    def block_cells(self, layer, i0, j0, i1, j1, levels=(0, 1)):
        """Permanently set cells i0..i1 x j0..j1 (inclusive) of one layer (any router
        layer) to BLOCK on the given levels (0 = T, 1 = W; class mode: 0 = every track
        level, 1 = every via level).

        Same effect as `r.T[layer][idx] = r.W[layer][idx] = BLOCK` on each cell,
        but also valid after snapshot()."""
        if self._ct is not None:
            levels = self._class_levels_of(levels, "block_cells")
        for level in levels:
            _check(self._L.rt_claim_rect(self._r, BLOCK, level, layer, i0, j0, i1, j1))

    def block_rect(self, x0, y0, x1, y1):
        """BLOCK on every layer and novia (a keep-out).  Class mode: every level and every
        no-via plane."""
        G, NX, NY = self.G, self.NX, self.NY
        self.claim_rect(BLOCK, tuple(range(self._nl)), x0, y0, x1, y1, 0.0, 0.0)
        box = (max(0, int(x0 / G)), max(0, int(y0 / G)), min(NX - 1, int(x1 / G) + 1),
               min(NY - 1, int(y1 / G) + 1))
        if self._ct is None:
            _check(self._L.rt_novia_rect(self._r, *box))
        else:
            for s in range(self._ct.nplanes):
                _check(self._L.rt_novia_rect_n(self._r, s, *box))

    def add_pad(self, net, layers, cx, cy, x0, y0, x1, y1, power, allow_vias=False):
        """A pad of net on layers: centre (cx, cy), rectangle x0..x1 x y0..y1 (mm).  Claims
        the rectangle grown by the pad clearance on every level, and keeps vias off the pad
        and a margin around it (novia; class mode: every no-via plane, by its via size),
        for every net, its own too.  allow_vias=True leaves that no-via zone out: a via of
        any net may then go there as the levels allow (the pad's own net next to or in its
        pad).  Class mode: the margins come from the class of net (README "Net classes")."""
        G, NX, NY = self.G, self.NX, self.NY
        ct = self._ct
        if ct is None:
            self.claim_rect(net, layers, x0, y0, x1, y1,
                            self.pad_clear[0] + G * power, self.pad_clear[1] + G * power)
            zones = (self.pad_novia,)
        else:
            k = self._class_of(net)
            self._rect_levels(net, layers, x0, y0, x1, y1,
                              [m + G * power for m in ct.cls[k]["pad_margin"]])
            zones = ct.zone
        if not allow_vias:
            for s, d in enumerate(zones):
                box = (max(0, int((x0 - d) / G)), max(0, int((y0 - d) / G)),
                       min(NX - 1, int((x1 + d) / G) + 1), min(NY - 1, int((y1 + d) / G) + 1))
                if ct is None:
                    _check(self._L.rt_novia_rect(self._r, *box))
                else:
                    _check(self._L.rt_novia_rect_n(self._r, s, *box))
        cells = self.padcell.setdefault(net, {})
        for j in range(int(y0 / G) + 1, int(y1 / G) + 1):
            for i in range(int(x0 / G) + 1, int(x1 / G) + 1):
                if x0 < i * G < x1 and y0 < j * G < y1:
                    for layer in layers:
                        cells[(layer, j * NX + i)] = (cx, cy)
        if self._lk is not None and self._lk.planes:
            self._cut_pad(net, layers, x0, y0, x1, y1, power)

    def via_ok(self, idx, net):
        """True if a via of net fits at cell idx: novia is 0 and level 1 (W) is 0 or net
        on every layer (also layers of mode "none").  Class mode: the no-via plane and the
        via level of net's class."""
        if self._ct is not None:
            c = self._ct.cls[self._class_of(net)]
            return _check(self._L.rt_via_ok_nv(self._r, idx, net, c["via_level"],
                                                c["plane"])) == 1
        return _check(self._L.rt_via_ok(self._r, idx, net)) == 1

    # -- fixed copper (README "Fixed copper") ---------------------------------------------
    def add_fixed_segment(self, net, layer, x0, y0, x1, y1, width):
        """Fixed copper: a track of net on router layer layer from (x0, y0) to (x1, y1) (mm,
        router grid), width mm wide, that is already on the board.  Its claims are permanent
        (never ripped, also after snapshot()), it is not in routes(), and route_net can join
        it (see cluster()).  Returns the piece's id (0, 1, ... in the order laid)."""
        self._fixed_args(net, "add_fixed_segment")
        if isinstance(layer, bool) or not isinstance(layer, int) or not 0 <= layer < self._nl:
            raise ValueError("add_fixed_segment: layer %r is not a router layer (0 to %d)"
                             % (layer, self._nl - 1))
        w = self._fixed_mm("add_fixed_segment", "width", width)
        a = self._fixed_point("add_fixed_segment", x0, y0)
        b = self._fixed_point("add_fixed_segment", x1, y1)
        return self._lay_fixed("segment", net, (layer,), a, b, w, None,
                               (float(x0), float(y0), float(x1), float(y1)))

    def add_fixed_via(self, net, x, y, dia, drill):
        """Fixed copper: a through via of net at (x, y) (mm, router grid), dia mm across with a
        drill mm hole, already on the board; as add_fixed_segment.  Returns the piece's id."""
        self._fixed_args(net, "add_fixed_via")
        d = self._fixed_mm("add_fixed_via", "dia", dia)
        h = self._fixed_mm("add_fixed_via", "drill", drill)
        if h >= d:
            raise ValueError("add_fixed_via: drill %r mm is not smaller than dia %r mm"
                             % (drill, dia))
        a = self._fixed_point("add_fixed_via", x, y)
        return self._lay_fixed("via", net, tuple(range(self._nl)), a, a, d, h,
                               (float(x), float(y), float(x), float(y)))

    def _fixed_args(self, net, what):
        if isinstance(net, bool) or not isinstance(net, int) or not 0 < net < BLOCK:
            raise ValueError("%s: net %r is not an int from 1 to BLOCK - 1" % (what, net))
        self._refuse_locked(what, net)

    @staticmethod
    def _fixed_mm(what, name, v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or \
                not 0 < v < 1e6:
            raise ValueError("%s: %s %r is not a number > 0 (mm)" % (what, name, v))
        return float(v)

    def _fixed_point(self, what, x, y):
        """(x, y) mm as nm, checked to lie on the grid (0 .. (n - 1) * cell, 1 nm slack)."""
        out = []
        for v, n in ((x, self.NX), (y, self.NY)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError("%s: coordinate %r is not a number (mm)" % (what, v))
            q = _nm(v)
            if not -1 <= q <= (n - 1) * _nm(self.G) + 1:
                raise ValueError("%s: (%r, %r) mm is outside the grid (0 to %g x %g mm)"
                                 % (what, x, y, (self.NX - 1) * self.G, (self.NY - 1) * self.G))
            out.append(q)
        return tuple(out)

    def _fixed_dists(self, kind, net, w, drill):
        """(per level: claim distance in nm, the class of net or None, its track levels): the
        distances of a fixed piece of width (via: dia) w and drill (README "Fixed copper")."""
        ct = self._ct
        if ct is None:
            dl = [_nm(w / 2 + m) for m in self.pad_clear]
            return dl, None, [0]
        kc = self._class_of(net)
        c = ct.cls[kc]
        cl = c["clearance"]
        if kind == "via":
            h = max(w / 2 + cl, drill / 2 + ct.rules["hole_clearance"]) - cl
        else:
            h = w / 2
        dl = [_nm(max(h + max(cl, key[2]) + key[1] for key in lv["keys"])) for lv in ct.levels]
        ks = [kc] + ([c["fallback"]] if c["fallback"] else [])
        lev = sorted({ct.cls[k]["level"] for k in ks} - {ct.cls[k]["via_level"] for k in ks})
        return dl, kc, lev

    def _lay_fixed(self, kind, net, layers, a, b, w, drill, mm):
        L, NX, NY, nc = self._L, self.NX, self.NY, self.NC
        gn = _nm(self.G)
        ct, lk = self._ct, self._lk
        dl, kc, over = self._fixed_dists(kind, net, w, drill)
        es = ct is not None and ct.edge_safe
        claims = fixed_cells(a, b, dl, gn, NX, NY, es)
        centre = centre_cells(a, b, gn, NX, NY)
        ng = self._nl * self._nlev
        writes = []                         # (g, cells) permanent claims, in order
        for lev, s in enumerate(dl):
            for layer in layers:
                writes.append((lev * self._nl + layer, claims[s]))
        if kind == "via":                   # the via centre spacing on each no-via plane
            if ct is None:                  # the disc rule of r_via_space around the centre
                rs = self.r_via_space
                lim = (rs * rs + rs) * gn * gn
                ci, cj = a[0] // gn, a[1] // gn
                nv = sorted(q * NX + p for q in range(max(0, cj - rs - 1), min(NY - 1, cj + rs + 2) + 1)
                            for p in range(max(0, ci - rs - 1), min(NX - 1, ci + rs + 2) + 1)
                            if (p * gn - a[0]) ** 2 + (q * gn - a[1]) ** 2 <= lim)
                writes.append((ng, nv))
            else:
                sp = [_nm(drill / 2 + ct.rules["hole_to_hole"] + d / 2) for _, d in ct.planes]
                cells = fixed_cells(a, b, sp, gn, NX, NY)
                for s, x in enumerate(sp):
                    writes.append((ng + s, cells[x]))
        cuts = []                           # (plane, cells) the piece cuts
        if lk is not None and lk.planes:
            nnv = len(self.novia_planes)
            for pl in lk.planes:
                if pl["net"] == net or pl["layer"] not in layers:
                    continue
                cl = pl["pad"][kc]
                if kind == "via":
                    ap = pl["antipad"]
                    ap = ap.get(kc) if isinstance(ap, dict) else ap
                    s = max(w / 2 + cl, ap or 0.0)
                    if ct is not None:
                        s = max(s, drill / 2 + ct.rules["hole_clearance"])
                else:
                    s = w / 2 + cl
                cells = fixed_cells(a, b, [_nm(s)], gn, NX, NY)[_nm(s)]
                cuts.append((pl, cells))
                writes.append((ng + nnv + pl["p"], cells))
            for pl, cells in cuts:          # copper a caller lays: a split is only reported
                split, out = self._plane_test(pl, cells, [0] * len(cells))
                if split:
                    self._warn("plane_split", {
                        "what": "add_fixed_" + kind, "net": net,
                        "layer": self.layer_names[pl["layer"]], "plane_net": pl["net"],
                        "raw": (out[0], out[2]), "eroded": (out[1], out[3])})
        for g, cells in writes:
            if cells:
                ia = array.array("i", cells)
                _check(L.rt_claim_cells(self._r, net, g, ia.buffer_info()[0], len(ia)))
        ccells = [(layer, idx) for layer in layers for idx in centre]
        ov = [(lev * self._nl + layer, array.array("i", centre)) for lev in over
              for layer in layers] if centre else []
        self._fixed_override(net, ov)
        fx = self._fx
        if fx is None:
            fx = self._fx = SimpleNamespace(pieces=[], proj={})
        proj = fx.proj.setdefault(net, {})
        pads = self.padcell.setdefault(net, {})
        for layer, idx in ccells:
            p = proj.get((layer, idx))
            if p is None:
                p = proj[(layer, idx)] = _project((idx % NX) * gn, (idx // NX) * gn, *a, *b)
            pads.setdefault((layer, idx), p)
        pid = len(fx.pieces)
        fx.pieces.append(SimpleNamespace(
            id=pid, kind=kind, net=net, layers=layers, a=a, b=b, w=w, drill=drill, mm=mm,
            centre=ccells, over=ov, cls=kc))
        return pid

    def _fixed_override(self, net, ov):
        """The centre-line cells of a fixed piece take net on its track levels (rt_set_cells)."""
        for g, ia in ov:
            _check(self._L.rt_set_cells(self._r, net, g, ia.buffer_info()[0], len(ia)))

    @property
    def fixed(self):
        """[(kind, net, layer, x0, y0, x1, y1, width, drill)]: the fixed copper, by piece id;
        kind "segment" (drill None) or "via" (layer None: every layer; x1, y1 = x0, y0;
        width: its diameter)."""
        if self._fx is None:
            return []
        return [(p.kind, p.net, p.layers[0] if p.kind == "segment" else None) + p.mm +
                (p.w, p.drill) for p in self._fx.pieces]

    def fixed_cells(self, piece):
        """The centre-line cells [(layer, idx)] of fixed piece `piece` (its id): the cells
        route_net may join it at."""
        if self._fx is None or isinstance(piece, bool) or not isinstance(piece, int) or \
                not 0 <= piece < len(self._fx.pieces):
            raise ValueError("fixed_cells: %r is not a fixed piece id" % (piece,))
        return list(self._fx.pieces[piece].centre)

    def cluster(self, net, items):
        """route_net pad entries of net from items: pad entries (cx, cy, layers, cells, label,
        ...) and fixed piece ids (of net).  Fixed pieces are merged with the pads and pieces
        they touch (README "Fixed copper") into one entry, so that route_net reaches each
        group once; pads are joined only through pieces.  A group is the first pad's entry
        (its type, label and fields after the label kept) with the layers and cells of the
        whole group; a group of pieces only is (cx, cy, layers, cells, "fixed <id>"), cx, cy the
        middle of its first piece.  A pad that touches nothing is returned as it is.  Groups
        come in the order of their first item."""
        fx = self._fx
        gn = _nm(self.G)
        NX = self.NX
        norm = []
        for it in items:
            if isinstance(it, int) and not isinstance(it, bool):
                if fx is None or not 0 <= it < len(fx.pieces):
                    raise ValueError("cluster: %r is not a fixed piece id" % (it,))
                pc = fx.pieces[it]
                if pc.net != net:
                    raise ValueError("cluster: fixed piece %d is of net %d, not %r"
                                     % (it, pc.net, net))
                norm.append((False, pc, set(pc.layers), set(pc.centre)))
                continue
            try:
                cx, cy = float(it[0]), float(it[1])
                lay = {int(l) for l in it[2]}
                cells = {(int(l), int(i)) for l, i in it[3]}
                it[4]
            except Exception:
                raise ValueError("cluster: %r is neither a fixed piece id nor a pad entry "
                                 "(cx, cy, layers, cells, label, ...)" % (it,))
            norm.append((True, (it, _nm(cx), _nm(cy)), lay, cells))
        n = len(norm)
        parent = list(range(n))

        def root(k):
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        def touch(x, y):
            if x[0]:
                x, y = y, x
            pc, shared = x[1], x[2] & y[2]
            if not shared:
                return False
            if not y[0]:                    # two pieces: their copper touches on a layer
                q = y[1]
                num, den = _seg_seg_d2(pc.a, pc.b, q.a, q.b)
                return 4 * num <= (_nm(pc.w) + _nm(q.w)) ** 2 * den
            h2 = _nm(pc.w) ** 2             # (2 * half width)^2: compare 4 * d^2 with it
            if any(c in x[3] for c in y[3] if c[0] in shared):
                return True                 # a pad cell is a centre-line cell of the piece
            (_, px, py) = y[1]
            for qx, qy in [(px, py)] + [((i % NX) * gn, (i // NX) * gn)
                                        for l, i in y[3] if l in shared]:
                num, den = _pt_seg_d2(qx, qy, *pc.a, *pc.b)
                if 4 * num <= h2 * den:     # the pad's centre or a pad cell on its copper
                    return True
            return False
        for i in range(n):
            for j in range(i + 1, n):
                if (norm[i][0] and norm[j][0]) or root(i) == root(j):
                    continue
                if touch(norm[i], norm[j]):
                    parent[root(j)] = root(i)
        groups = {}
        for k in range(n):
            groups.setdefault(root(k), []).append(k)
        out = []
        for members in sorted(groups.values()):
            if len(members) == 1 and norm[members[0]][0]:
                out.append(items[members[0]])
                continue
            layers = sorted(set().union(*(norm[k][2] for k in members)))
            cells = sorted(set().union(*(norm[k][3] for k in members)))
            pads = [norm[k][1][0] for k in members if norm[k][0]]
            if pads:
                p = pads[0]
                e = [p[0], p[1], tuple(layers), cells] + list(p[4:])
                out.append(e if isinstance(p, list) else tuple(e))
            else:
                pc = norm[members[0]][1]
                out.append((round((pc.mm[0] + pc.mm[2]) / 2, 6), round((pc.mm[1] + pc.mm[3]) / 2, 6),
                            tuple(layers), cells, "fixed %d" % pc.id))
        return out

    # -- rip-up support ------------------------------------------------------
    def snapshot(self):
        """Everything committed so far (pads, plane stubs, escapes) becomes permanent.
        Locked nets become permanent too and are no longer locked (locked is empty after).
        With fixed copper, each piece's centre-line cells first take its net again on its
        track levels (pads or pieces laid after it may have claimed them).  Active
        reservations stay (not permanent: release() still removes them); used ones end, and
        the anchors an active one's net has reached so far are no longer needed (README
        "Reservations")."""
        if self._fx is not None:
            for pc in self._fx.pieces:
                self._fixed_override(pc.net, pc.over)
        moved = _check(self._L.rt_snapshot(self._r))
        self._snap = copy.deepcopy((self.edges, self.stubs, self.vias, self._ew, self._vcls,
                                    self._lkr))
        self.log = {}
        self.rips = 0
        if self._nrips or self._rc is not None:
            self._nrips = {}                # the per-net rip counts start again (set_net max_rips)
            self._rc = None                 # and so does the rip-cycle history
        rids = None
        if self._rs is not None:
            rids = sorted(self._rs.res)
            self._res_snapshot()
        if self._locked or rids:
            nets = sorted(self._locked)
            self._locked = set()            # the C core unpinned them
            if moved:
                payload = {"cells": moved, "nets": nets}
                if rids:
                    payload["reservations"] = rids
                self._warn("direct_write", payload)

    def rip(self, net):
        """Remove everything net committed since snapshot() (grids and bookkeeping).
        A locked net is refused (RouterError).  After snapshot(), the net's used
        reservations are restored (README "Reservations")."""
        if self._locked and net in self._locked:
            raise RouterError("rip: net %s is locked; unlock() it first" % (net,))
        _check(self._L.rt_rip(self._r, net))
        if self._snap is None:
            return
        if self._rs is not None:
            self._res_rip(net)
        for live, snap in zip((self.edges, self.stubs, self.vias, self._ew, self._vcls,
                               self._lkr), self._snap):
            if net in snap:
                live[net] = copy.deepcopy(snap[net])
            else:
                live.pop(net, None)

    def rebuild(self, drop):
        """Remove the nets named in drop (names as in self.log).

        Same result as the reference's restore-and-replay, done incrementally.
        A name whose net is locked is skipped: nothing is ripped and its log entry
        stays.  Returns the skipped names, in drop's order ([] if none)."""
        skipped = []
        for name in drop:
            if self._locked:
                items = self.log.get(name)
                if items and items[0][0] in self._locked:
                    skipped.append(name)
                    continue
            items = self.log.pop(name, None)
            if items:
                self.rip(items[0][0])
        return skipped

    # -- locks -----------------------------------------------------------------
    def lock(self, net):
        """Lock net (an int, 0 < net < BLOCK): its copper stays as it is until unlock()
        or the next snapshot().

        After snapshot(), the net's claims count as permanent: a relaxed search (rip-up)
        cannot cross them, so route_net never rips the net; rip() and rebuild() leave it.
        route_net, commit, add_via and drop_to_plane on a locked net raise RouterError.
        Before snapshot() every claim is permanent already, so lock only records the
        net (and those calls raise).  snapshot() makes a locked net's copper permanent
        and ends its lock.  Locking a locked net does nothing.  Direct writes to
        T / W / novia / hardT / hardW / hard_novia on cells of a locked net are not
        supported (see README)."""
        net = self._lock_net(net)
        if net in self._locked:
            return
        if self._snap is not None:
            _check(self._L.rt_pin(self._r, net))
        self._locked.add(net)

    def unlock(self, net):
        """End net's lock: the grids are again exactly those of a router that never
        locked it.  Unlocking a net that is not locked does nothing."""
        net = self._lock_net(net)
        if net not in self._locked:
            return
        if self._snap is not None:
            _check(self._L.rt_unpin(self._r, net))
        self._locked.discard(net)

    @property
    def locked(self):
        """The locked nets, a sorted tuple."""
        return tuple(sorted(self._locked))

    @staticmethod
    def _lock_net(net):
        if isinstance(net, bool) or not isinstance(net, int) or not 0 < net < BLOCK:
            raise ValueError("lock: net %r is not an int from 1 to BLOCK - 1" % (net,))
        return net

    def _refuse_locked(self, what, net):
        if self._locked and net in self._locked:
            raise RouterError("%s: net %s is locked; unlock() it first" % (what, net))

    # -- reservations (README "Reservations") -------------------------------------------
    def reserve(self, net, cells=None, area=None, layers=None, wide=False, power=0, cls=None,
                anchors=None):
        """Reserve room for net (an int, 0 < net < BLOCK): no other net's search enters it,
        no relaxed search crosses it and route_net never rips it, while net's own searches
        go through it as through its own copper.  Returns the reservation's id (1, 2, ...).

        Exactly one of:
        cells: [(layer, idx)]: around each cell, what a commit of net through it claims on
        every level of its layer: a disc of the track radii (wide; power: that many extra
        cells; class mode: the radii of class cls, None: the net's class).  Layer changes
        are not reserved (lay a planned via with add_fixed_via).
        area: (x0, y0, x1, y1) mm: on each router layer in layers (default: every layer),
        every level, the cells claim_rect claims for that rectangle with no margin.

        anchors: [(layer, idx)]: when every anchor is a cell of paths net committed
        (commit, route_net, drop_to_plane), the reservation is used: after snapshot() it
        then holds nothing (the cells net did not use are free to every net) until net is
        ripped, which restores it; before snapshot() it ends.  Default: the first and the
        last of cells; for an area none.  An empty list: never used (release() ends it).
        A reservation is not copper: it cuts no plane, is not in routes() and survives
        snapshot() while it is not used.  Reservations live in the C core's base model with
        the locks: direct writes to T / W / hardT / hardW on reserved cells are not
        supported (snapshot() warns about them)."""
        net = self._res_net("reserve", net)
        NC, L = self.NC, self._L
        if (cells is None) == (area is None):
            raise ValueError("reserve: give cells or area (exactly one)")
        if cells is not None:
            if layers is not None:
                raise ValueError("reserve: layers goes with area, not cells")
            cl = self._res_cells("reserve", "cells", cells)
            if not cl:
                raise ValueError("reserve: cells is empty")
            p = int(power)
            if self._ct is None and cls is None:
                r_t, r_w = self.r_wide if wide else self.r_track
                rad = [r_t + p, r_w + p]
            else:
                kc = self._cls_arg(net, cls, "reserve")
                rad = [x + p for x in self._ct.cls[kc]["rad_track"]]
            ra = self._radii(rad)
            if anchors is None:
                anchors = [cl[0], cl[-1]]
            kind, box, lay, cbox = "cells", None, None, None
        else:
            if cls is not None or wide or power:
                raise ValueError("reserve: wide, power and cls go with cells, not area")
            try:
                box = tuple(float(v) for v in area)
            except Exception:
                box = ()
            if len(box) != 4 or not all(math.isfinite(v) for v in box):
                raise ValueError("reserve: area %r is not (x0, y0, x1, y1) in mm" % (area,))
            lay = tuple(range(self._nl)) if layers is None else tuple(layers)
            for l in lay:
                if isinstance(l, bool) or not isinstance(l, int) or not 0 <= l < self._nl:
                    raise ValueError("reserve: layer %r is not a router layer (0 to %d)"
                                     % (l, self._nl - 1))
            if anchors is None:
                anchors = []
            kind, cl, rad = "area", [], None
            G, NX, NY = self.G, self.NX, self.NY
            x0, y0, x1, y1 = box
            cbox = (max(0, int(x0 / G - 1e-6) + (1 if x0 > 0 else 0)),
                    max(0, int(y0 / G - 1e-6) + (1 if y0 > 0 else 0)),
                    min(NX - 1, int(x1 / G + 1e-6)), min(NY - 1, int(y1 / G + 1e-6)))
            if cbox[0] > cbox[2] or cbox[1] > cbox[3] or not lay:
                raise ValueError("reserve: area %r on layers %r holds no cell of the grid"
                                 % (area, lay))
        an = self._res_cells("reserve", "anchors", anchors)
        rid = _check(L.rt_reserve(self._r, net))
        try:
            if kind == "cells":
                a, ptr = _cells(cl, NC)
                _check(L.rt_res_path(self._r, rid, ptr, len(a), ra))
            else:
                for l in lay:
                    _check(L.rt_res_rect(self._r, rid, l, *cbox))
        except BaseException:
            L.rt_release(self._r, rid)
            raise
        rs = self._rs
        if rs is None:
            rs = self._rs = SimpleNamespace(res={}, by_net={})
        rs.res[rid] = SimpleNamespace(
            rid=rid, net=net, kind=kind, cells=cl, rad=rad, area=box, layers=lay, box=cbox,
            anchors=set(an), cov=set(), state="active")
        rs.by_net.setdefault(net, set()).add(rid)
        return rid

    def release(self, rid):
        """End reservation rid (active or used): its cells hold again exactly what they hold
        on a router that never reserved them."""
        rs = self._rs
        if isinstance(rid, bool) or not isinstance(rid, int) or rs is None or rid not in rs.res:
            raise ValueError("release: %r is not the id of a reservation (live ones: %s)"
                             % (rid, ", ".join(map(str, sorted(rs.res))) if rs else "none"))
        self._res_drop(rid)

    def release_net(self, net):
        """release() every reservation of net; returns their ids, ascending ([] if none)."""
        net = self._res_net("release_net", net)
        rids = sorted(self._rs.by_net.get(net, ())) if self._rs is not None else []
        for rid in rids:
            self.release(rid)
        return rids

    @property
    def reservations(self):
        """{rid: (net, state)} of the live reservations, state "active" or "used"."""
        if self._rs is None:
            return {}
        return {rid: (x.net, x.state) for rid, x in sorted(self._rs.res.items())}

    def reservation(self, rid):
        """A copy of reservation rid: a namespace with rid, net, kind ("cells" or "area"),
        cells, rad (the radius per level of cells), area, layers, box (the area's cells,
        (i0, j0, i1, j1) inclusive), anchors (the anchors still needed, a set), cov (those of
        them reached since snapshot() or the net's last rip) and state."""
        if self._rs is None or rid not in self._rs.res:
            raise ValueError("reservation: %r is not the id of a reservation" % (rid,))
        return copy.deepcopy(self._rs.res[rid])

    def block_vias(self, x0, y0, x1, y1, net=None):
        """No via of any net (its own too) in the rectangle x0..x1 x y0..y1 (mm): the cells
        block_rect keeps vias off, on novia (class mode: every no-via plane).  The track
        levels are not touched.  net None: permanent.  A net (0 < net < BLOCK): the area is
        claimed for net as its vias' no-via discs are: owned by net after snapshot(), so
        rip(net) removes it; permanent before snapshot().  A locked net raises RouterError.
        Use it instead of writing novia directly."""
        if net is None:
            n = BLOCK
        else:
            n = self._res_net("block_vias", net)
            self._refuse_locked("block_vias", n)
        try:
            vals = [float(v) for v in (x0, y0, x1, y1)]
        except Exception:
            vals = []
        if len(vals) != 4 or not all(math.isfinite(v) for v in vals):
            raise ValueError("block_vias: (%r, %r, %r, %r) is not a rectangle in mm"
                             % (x0, y0, x1, y1))
        G, NX, NY = self.G, self.NX, self.NY
        x0, y0, x1, y1 = vals
        box = (max(0, int(x0 / G)), max(0, int(y0 / G)), min(NX - 1, int(x1 / G) + 1),
               min(NY - 1, int(y1 / G) + 1))
        if box[0] > box[2] or box[1] > box[3]:
            raise ValueError("block_vias: (%r, %r, %r, %r) holds no cell of the grid"
                             % (x0, y0, x1, y1))
        for s in range(len(self.novia_planes)):
            _check(self._L.rt_block_vias(self._r, n, s, *box))
        return box

    @staticmethod
    def _res_net(what, net):
        if isinstance(net, bool) or not isinstance(net, int) or not 0 < net < BLOCK:
            raise ValueError("%s: net %r is not an int from 1 to BLOCK - 1" % (what, net))
        return net

    def _res_cells(self, what, name, cells):
        """[(layer, idx)] of a reserve argument, checked; duplicates dropped, order kept."""
        out, seen = [], set()
        try:
            items = [(c[0], c[1]) for c in cells]
        except Exception:
            raise ValueError("%s: %s %r is not a list of (layer, idx)" % (what, name, cells))
        for l, i in items:
            if isinstance(l, bool) or isinstance(i, bool) or not isinstance(l, int) or \
                    not isinstance(i, int) or not 0 <= l < self._nl or not 0 <= i < self.NC:
                raise ValueError("%s: %s entry (%r, %r) is not a (layer, idx) cell of the grid"
                                 % (what, name, l, i))
            if (l, i) not in seen:
                seen.add((l, i))
                out.append((l, i))
        return out

    def _res_drop(self, rid):
        rs = self._rs
        x = rs.res.pop(rid)
        _check(self._L.rt_release(self._r, rid))
        s = rs.by_net[x.net]
        s.discard(rid)
        if not s:
            del rs.by_net[x.net]
        if not rs.res:
            self._rs = None

    def _res_commit(self, net, path):
        """After a commit of net: its active reservations whose anchors are now all on its
        committed paths are used (before snapshot(): ended)."""
        rs = self._rs
        rids = rs.by_net.get(net)
        if not rids:
            return
        cells = None
        for rid in sorted(rids):
            x = rs.res[rid]
            if x.state != "active" or not x.anchors:
                continue
            if cells is None:
                cells = {(int(l), int(i)) for l, i in path}
            x.cov |= x.anchors & cells
            if len(x.cov) == len(x.anchors):
                if self._snap is None:
                    self._res_drop(rid)
                else:
                    x.state = "used"
                    _check(self._L.rt_res_set(self._r, rid, 2))

    def _res_rip(self, net):
        """After rip(net) (snapshot() made): net's reservations need all their anchors again,
        and the used ones are active again."""
        rs = self._rs
        for rid in sorted(rs.by_net.get(net, ())):
            x = rs.res[rid]
            x.cov = set()
            if x.state == "used":
                x.state = "active"
                _check(self._L.rt_res_set(self._r, rid, 1))

    def _res_snapshot(self):
        """After rt_snapshot: the used reservations ended there; an active one no longer
        needs the anchors its net reached (that copper is permanent now)."""
        rs = self._rs
        for rid in sorted(rs.res):
            x = rs.res[rid]
            if x.state == "used":
                del rs.res[rid]
                s = rs.by_net[x.net]
                s.discard(rid)
                if not s:
                    del rs.by_net[x.net]
            else:
                x.anchors -= x.cov
                x.cov = set()
        if not rs.res:
            self._rs = None

    def owners(self, level, path):
        """Nets other claims of which (made since snapshot) cover any cell of path (cells
        on any layers) on level 0 (T) or 1 (W).  Replaces the reference's self.own lookup.
        Class mode: level 0 is every track level, 1 every via level (the union)."""
        if self._ct is None:
            return self._owners(level, path)
        out = set()
        for lev in self._class_levels_of((level,), "owners"):
            out |= self._owners(lev, path)
        return out

    def _owners(self, level, path):
        """owners() on one grid level (any level of the router)."""
        a, p = _cells(path, self.NC)
        cap = 256
        while True:
            out = (ctypes.c_int32 * cap)()
            n = _check(self._L.rt_owners(self._r, level, p, len(a), out, cap))
            if n <= cap:
                return set(out[:n])
            cap = n

    def path_free(self, level, path, net):
        """True if every cell of path (any layers) is 0 or net on level 0 (T) or 1 (W).
        Class mode: level 0 is every track level, 1 every via level (free on all)."""
        if self._ct is None:
            return self._path_free(level, path, net)
        return all(self._path_free(lev, path, net)
                   for lev in self._class_levels_of((level,), "path_free"))

    def _path_free(self, level, path, net):
        a, p = _cells(path, self.NC)
        return _check(self._L.rt_path_free(self._r, level, p, len(a), net)) == 1

    def owned_count(self, net):
        """Number of (grid, cell) claims net made since snapshot()."""
        return self._L.rt_owned_count(self._r, net)

    def search_stats(self):
        """{"pushes", "pops", "max_heap", "expanded"} of the last search."""
        out = (ctypes.c_int64 * 3)()
        self._L.rt_stats(self._r, out)
        return {"pushes": out[0], "pops": out[1], "max_heap": out[2],
                "expanded": self.last_expanded}

    # -- search ------------------------------------------------------------
    def encode(self, cells):
        """[(layer, idx)] -> array.array("i") accepted by search() as sources / targets."""
        return _cells(cells, self.NC)[0]

    def search(self, net, sources, targets, wide, goal=None, max_cost=None, via_goal=False,
               relax=False, no_via=None, via_cost=None, cls=None):
        """A* from a set of (layer, idx) to a set of (layer, idx).

        sources / targets may also be array.array("i") of encoded cells
        (layer * NC + idx), which skips the conversion (see encode()).
        Returns (path, new_via): path is a list of (layer, idx) or None.
        via_goal=True instead stops at the first cell where a via fits (or at a
        target); new_via is then True if the path ends at a new via site.
        relax=True may pass through cells claimed since snapshot() by other nets,
        at rip_cost per cell.  The path cost is left in self.last_cost.
        A router built with layers= or layer_cost= searches with rt_search_ml: a
        state is on any layer not of mode "none", and a via from layer l to layer m
        costs layer_cost[l][m].
        no_via=True: no layer change, and via_goal ends only at a target.
        via_cost (>= 0): this search's via cost; it replaces via_cost (the router's
        base) and keeps each layer pair's extra: a change from l to m costs
        max(0, via_cost + layer_cost[l][m] - VIA_COST); -1: the router's costs.
        None (both): the net's setting (set_net).  A search with either one in use
        runs on rt_search_ml; otherwise exactly as before.
        cls (class mode only): search at this class's track and via levels and no-via
        plane; None: the net's class (set_net).  wide is not used in class mode.
        Links layers (README "Links layers and planes"): a state on a links layer only
        inside its areas and within its link_max of a source or target cell; none for a
        net set use_links=False.
        """
        if self._lk is not None:            # route_net / drop_to_plane's extras for this search
            qin, self._qin, self._sq = self._qin, None, None
        NC = self.NC
        if self._ct is not None or cls is not None:
            lev, vlev, plane = self._search_levels(net, wide, cls)
        else:
            lev, vlev, plane = (1 if wide else 0), 1, 0
        sa = sources if isinstance(sources, array.array) else _cells(sources, NC)[0]
        ta = targets if isinstance(targets, array.array) else _cells(targets, NC)[0]
        sp = sa.buffer_info()[0] if sa else None
        tp = ta.buffer_info()[0] if ta else None
        if goal:
            has_goal, gi, gj = 1, int(goal[0]), int(goal[1])
        else:
            has_goal, gi, gj = 0, 0, 0
        if max_cost is not None:
            has_max, mc = 1, int(max_cost // 1)      # d > max_cost <=> d > floor(max_cost)
        else:
            has_max, mc = 0, 0
        if no_via is None and via_cost is None and not self._netopts:
            nv, vc = False, -1
        else:
            nv, vc = self._search_opts(net, no_via, via_cost)
        if self._lk is not None:
            return self._search_links(net, sa, ta, qin, lev, vlev, has_goal, gi, gj, has_max, mc,
                                      via_goal, relax, nv, vc, plane)
        if self._force_ml or nv or vc >= 0:     # the general search
            return self._run_ml(net, sa, ta, _NOCELLS, lev, vlev, has_goal, gi, gj,
                                has_max, mc, 0, via_goal, relax, nv, vc, (1 << self._nl) - 1,
                                plane)
        cost, new_via, expanded = ctypes.c_int64(), ctypes.c_int32(), ctypes.c_int64()
        n = self._L.rt_search(self._r, net, sp, len(sa), tp, len(ta), 1 if wide else 0,
                              has_goal, gi, gj, has_max, mc, 1 if via_goal else 0,
                              1 if relax else 0, ctypes.byref(cost), ctypes.byref(new_via),
                              ctypes.byref(expanded))
        if n < 0:
            self.last_status = None
            _check(n)
        self.last_expanded = expanded.value
        if n == 0:
            # only a search with max_cost can stop early; otherwise no path means exhausted
            self.last_status = self._L.rt_last_status(self._r) if has_max else 0
            self.last_cost = None
            return None, False
        self.last_status = 1
        buf = array.array("i", bytes(4 * n))
        self._L.rt_get_path(self._r, buf.buffer_info()[0], n)
        self.last_cost = cost.value
        return [divmod(c, NC) for c in buf], bool(new_via.value)

    def _class_of(self, net):
        """Class mode: the class of net (its set_net class, else the default class)."""
        s = self._netopts.get(net) if self._netopts else None
        return s["cls"] if s else self._ct.default

    def _cls_arg(self, net, cls, what):
        """The class a call of net uses: cls (checked), else the net's class."""
        if self._ct is None:
            raise ValueError("%s: cls=%r needs a router with a class table (classes=)"
                             % (what, cls))
        if cls is None:
            return self._class_of(net)
        if not isinstance(cls, str) or cls not in self._ct.cls:
            raise ValueError("%s: cls %r is not a class of the table (%s)"
                             % (what, cls, ", ".join(self._ct.names)))
        return cls

    def _search_levels(self, net, wide, cls):
        """(level, via_level, no-via plane) of a search: class mode from the class (cls or the
        net's); else level 1 if wide else 0, via level 1, plane 0."""
        if self._ct is None:
            self._cls_arg(net, cls, "search")       # raises: no class table
        c = self._ct.cls[self._cls_arg(net, cls, "search")]
        return c["level"], c["via_level"], c["plane"]

    # -- committing --------------------------------------------------------
    def commit(self, net, path, wide, power, end_via=False, cls=None):
        """Claim path [(layer, idx)] for net and record its edges, pad stubs and vias
        (wide: the wide radii and width; power: that many extra cells on every radius).
        Class mode: the radii and width of cls (None: the net's class); wide is not used.
        With planes, copper the caller commits (not route_net / drop_to_plane) that would split
        a plane is laid with a plane_split warning (README "Links layers and planes")."""
        self._refuse_locked("commit", net)
        if self._lk is not None:
            kc0 = None if (self._ct is None and cls is None) else self._cls_arg(net, cls, "commit")
            if self._lk.planes and not self._pchk:
                self._forced_check("commit", net, path, self._new_vias(net, path, end_via), kc0,
                                   wide, power)
            self._pchk += 1                 # its vias are checked above
            try:
                self._commit(net, path, wide, power, end_via, cls)
            finally:
                self._pchk -= 1
            return
        self._commit(net, path, wide, power, end_via, cls)

    def _commit(self, net, path, wide, power, end_via, cls):
        G, NX = self.G, self.NX
        if self._ct is None and cls is None:
            kc = None
            self.width[net] = self.TRACK_PWR if wide else self.width.get(net, self.TRACK)
            r_t, r_w = self.r_wide if wide else self.r_track
            r_t, r_w = r_t + int(power), r_w + int(power)     # power: extra cells
            a, p = _cells(path, self.NC)
            _check(self._L.rt_claim_path(self._r, net, p, len(a), r_t, r_w))
            w = self.TRACK_PWR if wide else self.TRACK
        else:
            kc = self._cls_arg(net, cls, "commit")
            c = self._ct.cls[kc]
            w = c["track"]
            self.width[net] = max(self.width.get(net, 0.0), w)
            a, p = _cells(path, self.NC)
            _check(self._L.rt_claim_path_ml(self._r, net, p, len(a),
                                            self._radii([x + int(power) for x in c["rad_track"]])))
        if self._lk is not None:            # the planes it cuts, the links it lays
            if self._lk.planes:
                self._cut_path(net, p, len(a), kc, wide, power)
            if self._lk.bits:
                self._record_links(net, path)
        edges = self.edges.get(net)
        if edges is None:
            edges = self.edges[net] = {layer: set() for layer in range(self._nl)}
        ew = self._ew.setdefault(net, {})
        cells = self.padcell.get(net, {})
        # An end that lands on copper this net already has there needs no stub to the pad centre:
        # it would only double up the connection.
        joined = set()
        if self.skip_joined_stubs:
            for layer, idx in (path[0], path[-1]):
                ij = (idx % NX, idx // NX)
                if any(ij in e for e in edges[layer]):
                    joined.add((layer, idx))
        for k in range(1, len(path)):
            layer, idx = path[k]
            pl, pidx = path[k - 1]
            ij = (idx % NX, idx // NX)
            if pl == layer:
                q = (pidx % NX, pidx // NX)
                e = (min(q, ij), max(q, ij))
                edges[layer].add(e)
                ew[(layer, e)] = w
            elif kc is None:
                self.add_via(net, ij[0], ij[1], power)
            else:
                self.add_via(net, ij[0], ij[1], power, cls=kc)
        fxp = self._fx.proj.get(net) if self._fx is not None else None
        for layer, idx in (path[0], path[-1]):
            c = cells.get((layer, idx))
            if c and (layer, idx) not in joined:
                x, y = (idx % NX) * G, (idx // NX) * G
                st = self.stubs.setdefault(net, [])
                if fxp is not None and fxp.get((layer, idx)) is c:
                    # a join to fixed copper: one stub to the nearest point of its centre line
                    if abs(x - c[0]) > 1e-6 or abs(y - c[1]) > 1e-6:
                        st.append((layer, c[0], c[1], x, y))
                        self._sw[(net,) + st[-1]] = w
                    continue
                if abs(x - c[0]) > 1e-6:
                    st.append((layer, c[0], c[1], x, c[1]))
                    self._sw[(net,) + st[-1]] = w       # the stub is as wide as the track it ends
                if abs(y - c[1]) > 1e-6:
                    st.append((layer, x, c[1], x, y))
                    self._sw[(net,) + st[-1]] = w
        if end_via:
            idx = path[-1][1]
            if kc is None:
                self.add_via(net, idx % NX, idx // NX, power)
            else:
                self.add_via(net, idx % NX, idx // NX, power, cls=kc)
        if self._rs is not None:            # reservations this commit uses (README "Reservations")
            self._res_commit(net, path)

    def add_via(self, net, i, j, power, cls=None):
        """A through via of net at cell (i, j) (nothing if the net has one there).  Class
        mode: the via size of cls (None: the net's class): its radii on every level and its
        hole-to-hole discs on every no-via plane."""
        self._refuse_locked("add_via", net)
        k = None if (self._ct is None and cls is None) else self._cls_arg(net, cls, "add_via")
        vs = self.vias.setdefault(net, set())
        if (i, j) in vs:
            return
        lk = self._lk
        if lk is not None and lk.planes and not self._pchk:   # the caller's own via
            self._forced_check("add_via", net, [], [j * self.NX + i], k, False, power)
        vs.add((i, j))
        p = int(power)
        if k is None:
            _check(self._L.rt_add_via(self._r, net, i, j, self.r_via[0] + p,
                                      self.r_via[1] + p, self.r_via_space))
        else:
            c = self._ct.cls[k]
            self._vcls.setdefault(net, {})[(i, j)] = k
            nv = (ctypes.c_int32 * len(c["rad_space"]))(*c["rad_space"])
            _check(self._L.rt_add_via_nv(self._r, net, i, j,
                                         self._radii([x + p for x in c["rad_via"]]), nv))
        if lk is not None and lk.planes:
            self._cut_via(net, i, j, power, k)

    # -- per-net settings ------------------------------------------------------
    def set_net(self, net, no_via=None, via_cost=None, cls=None, allow_fallback=None,
                use_links=None, max_rips=None):
        """Settings of one net (an int) that its later searches use.  None leaves a
        setting as it is.

        no_via: True: the net's searches (route_net, search) make no layer change and
        stop at no via site; its drop_to_plane routes nothing (failure reason
        "no_via").  False (default): vias allowed.
        via_cost: the net's own via cost, >= 0 (see search()); -1 (default): the
        router's via costs.
        max_rips: the net's own rip budget, >= 0: its own route_net calls make at most
        this many rip-ups between two snapshot() calls, on top of the router's max_rips
        (README "Per-net settings"); -1 (default): none of its own.  The count is the
        net's (all its route_net names), is not reset by rip(), rebuild() or set_net, and
        starts again at snapshot().
        cls, allow_fallback (class mode only; ValueError otherwise): the net's class (a
        name of the class table; default: the default class) and whether route_net and
        drop_to_plane may lay the class's fallback class when the class itself finds no
        path (default False).  Set a net's class before its add_pad calls: a pad's
        clearances come from the class its net has then.
        use_links (a router with links layers only; ValueError otherwise): False keeps the
        net's searches off every links layer (default True).
        Settings stay until changed; snapshot(), rip() and rebuild() keep them."""
        new = self._net_merge(net, no_via=no_via, via_cost=via_cost, cls=cls,
                              allow_fallback=allow_fallback, use_links=use_links,
                              max_rips=max_rips)
        if new == self._net_defaults:
            self._netopts.pop(net, None)
        else:
            self._netopts[net] = new

    def net_settings(self, net):
        """{"no_via": bool, "via_cost": int, "max_rips": int} of net (a copy; the defaults if
        never set);
        class mode also "cls" (the class name) and "allow_fallback"; a router with links
        layers also "use_links"."""
        return dict(self._netopts.get(net, self._net_defaults))

    def _net_merge(self, net, **given):
        """net's settings with the given ones (None: unchanged) applied, checked."""
        if isinstance(net, bool) or not isinstance(net, int):
            raise ValueError("set_net: net %r is not an int" % (net,))
        new = dict(self._netopts.get(net, self._net_defaults))
        for key, v in given.items():
            if v is None:
                continue
            if key == "use_links":
                if self._lk is None or not self._lk.bits:
                    raise ValueError("set_net: use_links needs a router with a links layer")
                if not isinstance(v, bool):
                    raise ValueError("use_links %r: True or False" % (v,))
                new[key] = v
            elif key in ("cls", "allow_fallback"):
                if self._ct is None:
                    raise ValueError("set_net: %s needs a router with a class table (classes=)"
                                     % key)
                if key == "cls" and (not isinstance(v, str) or v not in self._ct.cls):
                    raise ValueError("set_net: cls %r is not a class of the table (%s)"
                                     % (v, ", ".join(self._ct.names)))
                if key == "allow_fallback" and not isinstance(v, bool):
                    raise ValueError("allow_fallback %r: True or False" % (v,))
                new[key] = v
            else:
                new[key] = _net_value(key, v)
        return new

    def _search_opts(self, net, no_via, via_cost):
        """(no_via, via_cost) a search of net runs with: the arguments, or where one is
        None the net's setting."""
        s = self._netopts.get(net) if self._netopts else None
        nv = (s["no_via"] if s else False) if no_via is None else _net_value("no_via", no_via)
        vc = (s["via_cost"] if s else -1) if via_cost is None else _net_value("via_cost", via_cost)
        return nv, vc

    # -- nets --------------------------------------------------------------
    def route_net(self, net, name, pads, wide, power, no_via=None, via_cost=None):
        """pads: [(cx, cy, layers, cells, label, ...)].  Prim-style: grow one tree.

        If a pad cannot be reached, the path is searched again through other
        nets' tracks; the nets in the way are ripped up and returned so that
        the caller can route them again.  Rip-up needs snapshot() first, rips below
        max_rips, and, for a net with a rip budget of its own (set_net max_rips), the
        net's own rip-ups since snapshot() below it.  Rip-ups that go round in a cycle
        give a "rip_cycle" warning (a report only; README "Rip-cycle detection").
        no_via, via_cost: as in search(), for every search of this call; None takes
        the net's setting (set_net).  A locked net raises RouterError; a locked net is
        never ripped (a relaxed search cannot cross its copper).
        Class mode: wide is not used.  Each pad is searched at the net's class, then at
        the class's fallback class only if the net allows it (set_net allow_fallback),
        then through other nets' copper at the class and again (at the fallback class,
        if allowed); each fallback laid is appended to fallbacks.
        Links layers and planes (README "Links layers and planes"): a path whose link run
        is longer than its layer's link_max, or whose link run or via would split a plane
        of another net, is refused: its run (or via cell) is banned and the pad searched
        again, link_retries times, then once more with the links layers masked out.
        """
        self._refuse_locked("route_net", net)
        if no_via is None and via_cost is None and not self._netopts:
            opts = None                     # the searches of before, unchanged
        else:
            nv, vc = self._search_opts(net, no_via, via_cost)
            opts = {"no_via": nv, "via_cost": vc}
        ct = self._ct
        if ct is None:
            attempts = ((wide, False), (False, False), (wide, True), (False, True))
            kfb = None
        else:
            k = self._class_of(net)
            fb = ct.cls[k]["fallback"] if \
                self._netopts.get(net, self._net_defaults)["allow_fallback"] else None
            attempts = [(k, False)] + ([(fb, False)] if fb else []) + [(k, True), (fb or k, True)]
            kfb = (k, fb)
        G = self.G
        self.failed = [f for f in self.failed if f[0] != name]
        if self.failures:
            self.failures = {k: v for k, v in self.failures.items()
                             if not (isinstance(k, tuple) and k and k[0] == name)}
        NC = self.NC
        lk = self._lk
        if lk is not None and lk.planes and not self._baseline:
            self._plane_baseline()
        todo = list(pads[1:])
        tree = set(pads[0][3])
        tree_a = _cells(tree, NC)[0]        # the same cells, encoded once and extended
        done = [(pads[0][0], pads[0][1])]
        # links: the source cluster's pad cells (seeds of the links masks)
        seeds = {c[1] for c in pads[0][3]} if lk is not None else None
        ripped = []
        snapped = self._snap is not None
        nb = -1                             # the net's own rip budget (set_net max_rips)
        if self._netopts:
            s = self._netopts.get(net)
            if s is not None:
                nb = s["max_rips"]
        while todo:
            todo.sort(key=lambda p: min(abs(p[0] - x) + abs(p[1] - y) for x, y in done))
            p = todo.pop(0)
            targets = set(p[3])
            goal = (int(round(p[0] / G)), int(round(p[1] / G)))
            path = None
            relaxed = skipped = rip_fail = None     # for the failure reason only
            st = None
            if lk is not None:              # this pad's refused runs and vias
                st = SimpleNamespace(ban=set(), vban=set(), retries=0, masked=False,
                                     refused=None, seed=seeds | {c[1] for c in targets})
            for w, relax in attempts:
                if relax and (not snapped or self.rips >= self.MAX_RIPS or
                              (nb >= 0 and self._nrips.get(net, 0) >= nb)):
                    if not snapped:
                        skipped = "no snapshot() yet"
                    elif self.rips >= self.MAX_RIPS:
                        skipped = "rip-up budget used up (%d of %d)" % (self.rips, self.MAX_RIPS)
                    else:
                        skipped = "net rip budget used up (%d of %d)" % (
                            self._nrips.get(net, 0), nb)
                    break
                if st is not None:
                    path = self._links_search(net, tree_a, targets, goal, relax, w, opts, st,
                                              power)
                elif ct is not None:
                    path, _ = self.search(net, tree_a, targets, False, goal=goal, relax=relax,
                                          cls=w, **(opts or {}))
                elif opts is None:
                    path, _ = self.search(net, tree_a, targets, w, goal=goal, relax=relax)
                else:
                    path, _ = self.search(net, tree_a, targets, w, goal=goal, relax=relax, **opts)
                if relax:
                    relaxed = True
                if path is None:
                    continue
                if relax:
                    li = (1 if w else 0) if ct is None else ct.cls[w]["level"]
                    nets = self._owners(li, path)
                    nets.discard(net)
                    if self._locked:        # never on the path (their claims are hard)
                        nets -= self._locked
                    victims = [nm for nm, items in self.log.items() if items[0][0] in nets]
                    # for the rip-cycle report (reads only): each victim's net, and where the
                    # path crosses other nets' copper, before the rip-up frees it
                    vn = [(nm, self.log[nm][0][0]) for nm in victims]
                    box = self._contested_box(li, path, net) if vn else None
                    self.rips += 1
                    nr = self._nrips[net] = self._nrips.get(net, 0) + 1
                    self.rebuild(victims)
                    ripped += victims
                    if self.rips == self.MAX_RIPS:  # this call's own rip used the last of the budget
                        self._rip_budget_warning(name)
                    if nr == nb:                    # ... or the last of the net's own budget
                        self._net_rip_budget_warning(name, net, nb)
                    if vn:
                        self._rip_cycles(net, name, vn, box)
                    if not self._path_free(li, path, net):
                        rip_fail = "path still held by " + self._held_by(li, path, net, False)
                        path = None
                        continue
                break
            if path is None:
                self.failed.append((name, p[4]))
                if st is not None and st.refused is not None and rip_fail is None:
                    self._set_failure(name, p[4], st.refused[0], st.refused[1] + (
                        "; then no path with the links layers masked out" if st.masked else ""))
                else:
                    self._set_failure(name, p[4], *self._route_reason(
                        net, p, targets, goal, wide, relaxed, skipped, rip_fail,
                        opts is not None and opts["no_via"], kfb))
                continue
            if lk is not None:              # checked against the planes; links named
                self._lname = name
                self._pchk += 1
            try:
                if ct is None:
                    if wide and not w:
                        self.fallbacks.append((name, p[4], True, False))
                    self.log.setdefault(name, []).append((net, path, w, power))
                    self.commit(net, path, w, power)
                else:
                    if w != kfb[0]:
                        self.fallbacks.append((name, p[4], kfb[0], w))
                    self.log.setdefault(name, []).append((net, path, w, power))
                    self.commit(net, path, False, power, cls=w)
            finally:
                if lk is not None:
                    self._lname = None
                    self._pchk -= 1
            if seeds is not None:
                seeds |= {c[1] for c in targets}
            for c in path:
                if c not in tree:
                    tree.add(c)
                    tree_a.append(c[0] * NC + c[1])
            for c in targets:
                if c not in tree:
                    tree.add(c)
                    tree_a.append(c[0] * NC + c[1])
            done.append((p[0], p[1]))
        return ripped

    def drop_to_plane(self, net, name, pad, joined, max_cost=600):
        """Short stub from an SMD pad to a via into the plane (or to an existing stub).
        A net set no_via (set_net) is not searched: the pad fails with reason "no_via".
        A locked net raises RouterError.
        With planes, a via that would split a plane of another net counts as blocked: its
        cell is banned and the search goes on (README "Links layers and planes")."""
        self._refuse_locked("drop_to_plane", net)
        if self._netopts and self._netopts.get(net, _NET_DEFAULTS)["no_via"]:
            self.failed.append((name, pad[4]))
            self._set_failure(name, pad[4], "no_via",
                              "net %s is set no_via; drop_to_plane needs a via" % (net,))
            return False
        if self._lk is not None:
            return self._drop_links(net, name, pad, joined, max_cost)
        if self._ct is not None:
            k = self._class_of(net)
            fb = self._ct.cls[k]["fallback"] if \
                self._netopts.get(net, self._net_defaults)["allow_fallback"] else None
            for kk in [k] + ([fb] if fb else []):
                path, new_via = self.search(net, set(pad[3]), joined, False,
                                            max_cost=max_cost, via_goal=True, cls=kk)
                if path is not None:
                    self.commit(net, path, False, False, end_via=new_via, cls=kk)
                    if kk != k:
                        self.fallbacks.append((name, pad[4], k, kk))
                    joined.update(path)
                    return True
            self.failed.append((name, pad[4]))
            self._set_failure(name, pad[4], *self._drop_reason(net, pad, max_cost, (k, fb)))
            return False
        for wide in (True, False):
            path, new_via = self.search(net, set(pad[3]), joined, wide,
                                        max_cost=max_cost, via_goal=True)
            if path is not None:
                self.commit(net, path, wide, False, end_via=new_via)
                if not wide:
                    self.width[net] = min(self.width.get(net, self.TRACK), self.TRACK)
                    self.fallbacks.append((name, pad[4], True, False))
                joined.update(path)
                return True
        self.failed.append((name, pad[4]))
        self._set_failure(name, pad[4], *self._drop_reason(net, pad, max_cost))
        return False

    def _links_search(self, net, src, targets, goal, relax, w, opts, st, power):
        """route_net's search of one pad on a router with links layers or planes: search,
        and while the path is refused (_plane_refusal) ban its run or via and search again,
        link_retries times, then once more with the links layers masked out.  st: the pad's
        bans, retries and last refusal (kept across route_net's attempts)."""
        ct = self._ct
        while True:
            self._qin = {"ban": st.ban, "vban": st.vban, "seed": st.seed, "no_links": st.masked}
            if ct is not None:
                path, _ = self.search(net, src, targets, False, goal=goal, relax=relax, cls=w,
                                      **(opts or {}))
            else:
                path, _ = self.search(net, src, targets, w, goal=goal, relax=relax,
                                      **(opts or {}))
            if path is None:
                return None
            ref = self._plane_refusal(net, path, False, w if ct is not None else None,
                                      False if ct is not None else w, power)
            if ref is None:
                return path
            st.refused = ref[:2]
            st.ban.update(ref[2])
            st.vban.update(ref[3])
            if st.masked:
                return None
            st.retries += 1
            if st.retries > self._lk.retries:
                st.masked = True

    def _drop_links(self, net, name, pad, joined, max_cost):
        """drop_to_plane on a router with links layers or planes: as drop_to_plane, but a
        path whose via (or link run) would split a plane of another net is refused, its via
        cell (or run) banned and the search run again, up to _DROP_BANS times per width or
        class."""
        ct = self._ct
        if self._lk.planes and not self._baseline:
            self._plane_baseline()
        if ct is not None:
            k = self._class_of(net)
            fb = ct.cls[k]["fallback"] if \
                self._netopts.get(net, self._net_defaults)["allow_fallback"] else None
            tries = [(kk, False) for kk in [k] + ([fb] if fb else [])]
            kfb = (k, fb)
        else:
            tries = [(None, True), (None, False)]
            kfb = None
        refused = None
        for kk, wide in tries:
            ban, vban = set(), set()
            for _ in range(_DROP_BANS + 1):
                self._qin = {"ban": ban, "vban": vban}
                if ct is not None:
                    path, new_via = self.search(net, set(pad[3]), joined, False,
                                                max_cost=max_cost, via_goal=True, cls=kk)
                else:
                    path, new_via = self.search(net, set(pad[3]), joined, wide,
                                                max_cost=max_cost, via_goal=True)
                if path is None:
                    break
                ref = self._plane_refusal(net, path, new_via, kk, wide, 0)
                if ref is not None:
                    refused = ref[:2]
                    ban.update(ref[2])
                    vban.update(ref[3])
                    continue
                self._lname = name
                self._pchk += 1
                try:
                    if ct is not None:
                        self.commit(net, path, False, False, end_via=new_via, cls=kk)
                    else:
                        self.commit(net, path, wide, False, end_via=new_via)
                finally:
                    self._lname = None
                    self._pchk -= 1
                if ct is not None:
                    if kk != k:
                        self.fallbacks.append((name, pad[4], k, kk))
                elif not wide:
                    self.width[net] = min(self.width.get(net, self.TRACK), self.TRACK)
                    self.fallbacks.append((name, pad[4], True, False))
                joined.update(path)
                return True
        self.failed.append((name, pad[4]))
        if refused is not None:
            self._set_failure(name, pad[4], *refused)
        else:
            self._set_failure(name, pad[4], *self._drop_reason(net, pad, max_cost, kfb))
        return False

    # -- reports -------------------------------------------------------------
    def failure_reasons(self):
        """[(reason, detail)], one per entry of failed, in the same order.

        The reason recorded for (name, label) in failures, or ("caller", "") for
        an entry the router did not record (added or rewritten by the caller)."""
        out = []
        for f in self.failed:
            try:
                rd = self.failures.get((f[0], f[1]))
            except Exception:               # not a (name, label, ...) sequence, or unhashable
                rd = None
            out.append(rd if rd is not None else ("caller", ""))
        return out

    def on_warning(self, kind, payload):
        """Called with each warning after it is appended to warnings.  The default gives
        it to warnings.warn as a GridrouterWarning; assign r.on_warning to replace it."""
        warnings.warn(_warning_text(kind, payload), GridrouterWarning, stacklevel=5)

    def _warn(self, kind, payload):
        self.warnings.append((kind, payload))
        self.on_warning(kind, payload)

    def _rip_budget_warning(self, name):
        q = self.queue_remaining
        if callable(q):
            q = q()
        self._warn("rip_budget", {"name": name, "rips": self.rips, "max_rips": self.MAX_RIPS,
                                  "queue_remaining": q})

    def _net_rip_budget_warning(self, name, net, budget):
        q = self.queue_remaining
        if callable(q):
            q = q()
        self._warn("net_rip_budget", {"name": name, "net": net, "rips": self._nrips[net],
                                      "max_rips": budget, "queue_remaining": q})

    def _contested_box(self, level, path, net):
        """(i0, j0, i1, j1): the cell box of the cells of path that other nets' copper holds
        on level (what a relaxed search crossed); None if there is none."""
        g = self._grid[level]
        NX = self.NX
        i0 = j0 = 1 << 30
        i1 = j1 = -1
        for layer, idx in path:
            v = g[layer][idx]
            if v != 0 and v != net:
                i, j = idx % NX, idx // NX
                if i < i0:
                    i0 = i
                if i > i1:
                    i1 = i
                if j < j0:
                    j0 = j
                if j > j1:
                    j1 = j
        return None if i1 < 0 else (i0, j0, i1, j1)

    def _rip_cycles(self, net, name, vn, box):
        """The rip-cycle report, after a rip-up of route_net(net, name): vn [(victim name,
        victim net)], box the contested cell box (_contested_box).

        The detector keeps the last _RIP_CYCLE_WINDOW rip-ups since snapshot() as edges
        ripper -> victim (the latest box of each edge).  The new edge net -> v closes a cycle
        when the window has a path of edges from v back to net (the shortest, found
        breadth-first in net order).  A cycle is its set of nets.  When a set closes for the
        _RIP_CYCLE_REPEAT-th time and has a net that no earlier "rip_cycle" warning (since
        snapshot()) named, one "rip_cycle" warning names its nets and the box, in mm, of the
        contested cells of its edges; so a set is reported at most once, and a run gives at
        most one warning fewer than it has ripping nets.  Reads only: routing is the same with
        or without it."""
        rc = self._rc
        if rc is None:
            rc = self._rc = SimpleNamespace(ev=collections.deque(maxlen=_RIP_CYCLE_WINDOW),
                                            closed={}, named=set(), names={})
        rc.names[net] = name
        victims = sorted({v for _, v in vn})
        for nm, v in vn:
            rc.names[v] = nm
        rc.ev.append((net, victims, box))
        adj = {}                            # ripper -> {victim: latest box}, in the window
        for a, vs, b in rc.ev:
            d = adj.setdefault(a, {})
            for v in vs:
                d[v] = b
        for v in victims:
            prev = {v: None}                # breadth-first from v to net
            todo = collections.deque([v])
            while todo and net not in prev:
                x = todo.popleft()
                for y in sorted(adj.get(x, ())):
                    if y not in prev:
                        prev[y] = x
                        todo.append(y)
            if net not in prev:
                continue
            ring = [net]                    # net <- ... <- v
            while ring[-1] != v:
                ring.append(prev[ring[-1]])
            key = frozenset(ring)
            n = rc.closed[key] = rc.closed.get(key, 0) + 1
            if n < _RIP_CYCLE_REPEAT or key <= rc.named:    # not yet, or nothing new
                continue
            rc.named |= key
            boxes = []
            ring.reverse()                  # v -> ... -> net, then net -> v
            for a, b in zip(ring, ring[1:] + ring[:1]):
                bx = adj[a][b]
                if bx is not None:
                    boxes.append(bx)
            G = self.G
            area = None if not boxes else tuple(round(x * G, 6) for x in (
                min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes)))
            nets = sorted(key)
            self._warn("rip_cycle", {"nets": nets, "names": [rc.names[n] for n in nets],
                                     "area": area, "name": name, "rips": self.rips})

    def _set_failure(self, name, label, reason, detail):
        try:
            self.failures[(name, label)] = (reason, detail)
        except TypeError:                   # unhashable label: failure_reasons() gives "caller"
            pass

    def _kind(self, level, layer, idx, h):
        """What a permanent (hard grid) value h at a cell is: edge frame, pad, or other."""
        if h == BLOCK:
            m = self._edge_m[level] if self._edge_m is not None else 0
            i, j = idx % self.NX, idx // self.NX
            if i < m or j < m or i >= self.NX - m or j >= self.NY - m:
                return "edge"
            if any((layer, idx) in d for d in self.padcell.values()):
                return "pad"
            return "permanent"
        if self._rs is not None:
            rid = self._L.rt_res_at(self._r, level * self._nl + layer, idx)
            if rid > 0:
                return "net %d (reserved: reservation %d)" % (h, rid)
        if self._fx is not None and (layer, idx) in self._fx.proj.get(h, ()):
            return "fixed copper (net %d)" % h
        if (layer, idx) in self.padcell.get(h, ()):
            return "pad (net %d)" % h
        if self._locked and h in self._locked:
            return "net %d (locked)" % h
        return "net %d (permanent)" % h

    def _held_by(self, level, cells, net, hard_only):
        """Text naming what holds cells [(layer, idx)] against net on level 0 (T) / 1 (W):
        nets that claimed them since snapshot() ("net 3"), then permanent claims
        ("edge", "pad", "pad (net 4)", "net 5 (permanent)", "permanent").  hard_only:
        only the permanent grid counts (cells a relaxed search may cross are free)."""
        live = self._grid[level]
        hard = self._hard[level]
        kinds, held = set(), []
        for layer, idx in cells:
            v = (hard if hard_only else live)[layer][idx]
            if v == 0 or v == net:
                continue
            h = hard[layer][idx]
            if h != 0 and h != net:
                kinds.add(self._kind(level, layer, idx, h))
            else:
                held.append((layer, idx))
        nets = set()
        if held:
            nets = self._owners(level, held)
            nets.discard(net)
            if not nets:
                kinds.add("permanent")      # a direct grid write
        out = ["net %d" % n for n in sorted(nets)] + sorted(kinds)
        return ", ".join(out) if out else "nothing"

    def _blocked(self, level, cells, net, hard_too):
        """True if no cell of cells can be entered by net's search on level."""
        live = self._grid[level]
        hard = self._hard[level]
        for layer, idx in cells:
            v = live[layer][idx]
            if v == 0 or v == net:
                return False
            if hard_too:
                h = hard[layer][idx]
                if h == 0 or h == net:
                    return False
        return True

    def _centre_cells(self, p, goal):
        """The pad centre's cell on each of the pad's layers (both if they are unreadable)."""
        gi, gj = goal
        if not (0 <= gi < self.NX and 0 <= gj < self.NY):
            return []
        try:
            layers = [int(l) for l in p[2] if 0 <= int(l) < self._nl]
        except Exception:
            layers = list(range(self._nl))
        return [(l, gj * self.NX + gi) for l in sorted(set(layers))]

    def _no_free_cells(self, level, p, goal, net, hard_only):
        cells = self._centre_cells(p, goal)
        held = self._held_by(level, cells, net, hard_only) if cells else "nothing"
        return "no pad cells" + ("" if held == "nothing" else "; centre held by " + held)

    def _route_reason(self, net, p, targets, goal, wide, relaxed, skipped, rip_fail,
                      no_via=False, kfb=None):
        """(reason, detail) of a pad route_net could not reach, from the searches it ran.
        kfb (class mode): (the net's class, its fallback class or None if not allowed)."""
        if rip_fail is not None:
            return "rip_failed", rip_fail
        # every search ended at the thin width (level 0; class mode: the last class tried);
        # a relaxed one may cross cells claimed since snapshot(), so then only the
        # permanent grid blocks a target
        lv = 0 if kfb is None else self._ct.cls[kfb[1] or kfb[0]]["level"]
        if not targets:
            return "target_blocked", self._no_free_cells(lv, p, goal, net, bool(relaxed))
        if self._blocked(lv, targets, net, bool(relaxed)):
            return "target_blocked", self._held_by(lv, targets, net, bool(relaxed))
        if kfb is not None:
            text = self._class_text(kfb)
        else:
            text = "no path at %.2f mm" % (self.TRACK_PWR if wide else self.TRACK)
            if wide:
                text += " or at the fallback %.2f mm" % self.TRACK
        if skipped is not None:
            if no_via:
                text += "; no_via: the net may not change layer"
            return "rips_skipped", skipped + "; " + text
        if relaxed:
            text += ", not even through other nets' copper"
            if self._locked:
                text += " (locked nets are never crossed: %s)" % ", ".join(
                    "net %d" % n for n in sorted(self._locked))
            held = ["reservation %d of net %d" % (rid, x.net) for rid, x in
                    sorted(self._rs.res.items()) if x.net != net] if self._rs is not None else ()
            if held:
                text += " (reserved cells are never crossed: %s)" % ", ".join(held)
        if no_via:
            text += "; no_via: the net may not change layer"
        return "no_path", text

    def _class_text(self, kfb):
        """"no path at class <name> width <w> mm" (and its fallback, if one was tried)."""
        k, fb = kfb
        text = "no path at class %s width %.4g mm" % (k, self._ct.cls[k]["track"])
        if fb:
            text += " or at the fallback class %s width %.4g mm" % (fb, self._ct.cls[fb]["track"])
        return text

    def _drop_reason(self, net, pad, max_cost, kfb=None):
        """(reason, detail) of a pad drop_to_plane could not connect (its last search: thin;
        class mode: the last class tried, kfb as in _route_reason)."""
        lv = 0 if kfb is None else self._ct.cls[kfb[1] or kfb[0]]["level"]
        if self.last_status == 2:
            return "search_limit", "max_cost %s reached" % (max_cost,)
        try:
            cells = list(pad[3])
        except Exception:
            cells = []
        if not cells:
            try:
                goal = (int(round(pad[0] / self.G)), int(round(pad[1] / self.G)))
            except Exception:
                goal = (-1, -1)
            return "target_blocked", self._no_free_cells(lv, pad, goal, net, False)
        if self._blocked(lv, cells, net, False):
            return "target_blocked", self._held_by(lv, cells, net, False)
        if kfb is not None:
            return "no_path", "no via site or joined copper reachable: " + self._class_text(kfb)
        return "no_path", "no via site or joined copper reachable at %.2f mm or %.2f mm" % (
            self.TRACK_PWR, self.TRACK)

    # -- output ------------------------------------------------------------
    def routes(self, sizes=False):
        """Plain-data result: (segments, vias).

        segments: [(layer, x0, y0, x1, y1, width, net)] in mm from the grid
        origin (router layer: 0 = F.Cu, 1 = B.Cu by default, layer_names otherwise;
        a via joins every layer); collinear grid edges of equal width
        are merged and dangling spurs are dropped, as the reference emit() did.
        vias: [(x, y, net)]; sizes=True: [(x, y, net, dia, drill)] in mm, the via size of
        the class the via was laid at (class mode), None and None otherwise (the caller's
        default size).  Does not modify the router (the reference emit() pruned self.edges
        in place)."""
        G, NX = self.G, self.NX
        segs = []
        for net, layers in self.edges.items():
            ew = self._ew.get(net, {})
            for layer, edges0 in layers.items():
                edges = set(edges0)
                anchor = {(idx % NX, idx // NX) for (l, idx) in self.padcell.get(net, {})
                          if l == layer}
                anchor |= self.vias.get(net, set())
                while True:                 # drop spurs: unused ends of pin escapes
                    deg = {}
                    for a, b in edges:
                        deg[a] = deg.get(a, 0) + 1
                        deg[b] = deg.get(b, 0) + 1
                    spur = {e for e in edges
                            if any(deg[c] == 1 and c not in anchor for c in e)}
                    if not spur:
                        break
                    edges -= spur
                adj = {}
                for a, b in edges:
                    adj.setdefault(a, []).append(b)
                    adj.setdefault(b, []).append(a)
                seen = set()
                for a, b in sorted(edges):
                    if (a, b) in seen:
                        continue
                    d = (b[0] - a[0], b[1] - a[1])
                    w = ew[(layer, (a, b))]
                    start, end = a, b
                    seen.add((a, b))
                    while True:             # extend forward
                        nxt = (end[0] + d[0], end[1] + d[1])
                        e = (min(end, nxt), max(end, nxt))
                        if len(adj[end]) == 2 and e in edges and e not in seen \
                                and ew[(layer, e)] == w:
                            seen.add(e)
                            end = nxt
                        else:
                            break
                    while True:             # extend backward
                        nxt = (start[0] - d[0], start[1] - d[1])
                        e = (min(start, nxt), max(start, nxt))
                        if len(adj[start]) == 2 and e in edges and e not in seen \
                                and ew[(layer, e)] == w:
                            seen.add(e)
                            start = nxt
                        else:
                            break
                    segs.append((layer, start[0] * G, start[1] * G, end[0] * G, end[1] * G,
                                 w, net))
        for net, stubs in self.stubs.items():
            for layer, x0, y0, x1, y1 in stubs:
                segs.append((layer, x0, y0, x1, y1,
                             self._sw.get((net, layer, x0, y0, x1, y1), self.TRACK), net))
        if not sizes:
            vias = [(i * G, j * G, net) for net, vs in self.vias.items() for i, j in vs]
            return segs, vias
        vias = []
        for net, vs in self.vias.items():
            vc = self._vcls.get(net, {})
            for i, j in vs:
                k = vc.get((i, j))
                if k is None:
                    vias.append((i * G, j * G, net, None, None))
                else:
                    c = self._ct.cls[k]
                    vias.append((i * G, j * G, net, c["via_dia"], c["drill"]))
        return segs, vias
