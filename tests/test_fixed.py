# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Fixed copper: add_fixed_segment, add_fixed_via, cluster (RQ-8, README "Fixed copper").

1. Rasterisation against brute force: random segments and vias, with and without a class
   table (edge_safe on and off), at 2 and 4 layers; every value grid, no-via plane and cut
   plane equals a brute-force computation with exact fractions (claims: cells closer than s,
   edge_safe's steps; centre-line cells: the cell squares the centre line meets; their value
   on the track levels; the projections in padcell), also over other nets' claims.
2. The exact join: route_net reaches a slanted segment and a via; the path ends on a
   centre-line cell and its stub runs from the exact projection of that cell's centre on the
   centre line to the cell centre (no stub when the centre lies on the line).
3. Never ripped, never emitted: rip / rebuild of the piece's net and of other nets leave its
   claims; a relaxed search cannot cross them; routes() holds only the routed copper.
4. Joinable while ringed by other nets: pads of other nets (added before and after the piece)
   cover the centre line with their rings; the net joins it, in legacy and class mode.
5. cluster(): touching pieces and pads merge (exactly touching, and 1 nm apart does not),
   a floating piece is one entry; route_net then joins every group.
6. A fixed escape between fine-pitch pads, then its net routed to a pad on the other layer:
   the exact clearance checker of test_classes.py finds no via-to-pad (or other) error.
7. The base model: lock, unlock and snapshot with fixed copper laid over a locked net's
   cells give the grids of a router that never locked; plane cuts and the plane_split
   warning; failure reasons name fixed copper; argument checks.
8. Recording: FIXD at attach and per call, read back, check() clean, replay's fixed equal
   to Router.fixed, check()'s FIXD warnings; a major-1 recorder refuses fixed copper.

Run: python3 tests/test_fixed.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import math
import os
import tempfile
import unittest
from fractions import Fraction as Fr

from common import BLOCK, SCALE, gridrouter, rng_for
from test_classes import clearance_errors

STATS = {}
G = 0.1
GN = 100000                                 # the cell in nm


# -- brute force (exact fractions, written apart from gridrouter's integer code) ---------------
def bf_pt_seg2(p, a, b):
    """Squared distance from p to segment ab (Fractions)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = dx * dx + dy * dy
    t = Fr(0) if L == 0 else min(Fr(1), max(Fr(0), Fr((p[0] - a[0]) * dx + (p[1] - a[1]) * dy, L)))
    qx, qy = a[0] + t * dx - p[0], a[1] + t * dy - p[1]
    return qx * qx + qy * qy


def bf_seg_seg2(a, b, c, d):
    """Squared distance between segments ab and cd: 0 if they cross (parametric solve), else
    the least end-to-segment distance."""
    rx, ry = b[0] - a[0], b[1] - a[1]
    sx, sy = d[0] - c[0], d[1] - c[1]
    den = rx * sy - ry * sx
    if den != 0:
        qx, qy = c[0] - a[0], c[1] - a[1]
        t = Fr(qx * sy - qy * sx, den)
        u = Fr(qx * ry - qy * rx, den)
        if 0 <= t <= 1 and 0 <= u <= 1:
            return Fr(0)
    return min(bf_pt_seg2(a, c, d), bf_pt_seg2(b, c, d), bf_pt_seg2(c, a, b), bf_pt_seg2(d, a, b))


def bf_claims(a, b, s, nx, ny, edge_safe):
    """Cell indices claimed at distance s (nm) around centre line ab (nm): within a box that
    holds every cell within s + 2 cells."""
    i0, i1 = max(0, (min(a[0], b[0]) - s) // GN - 3), min(nx - 1, (max(a[0], b[0]) + s) // GN + 3)
    j0, j1 = max(0, (min(a[1], b[1]) - s) // GN - 3), min(ny - 1, (max(a[1], b[1]) + s) // GN + 3)
    s2 = s * s
    inside = {(i, j) for j in range(j0, j1 + 1) for i in range(i0, i1 + 1)
              if bf_pt_seg2((i * GN, j * GN), a, b) < s2}
    if edge_safe and s > 0:
        add = set()
        for j in range(j0, j1 + 1):
            for i in range(i0, i1 + 1):
                for di, dj in ((1, 0), (0, 1), (1, 1), (1, -1)):
                    p, q = (i, j), (i + di, j + dj)
                    if not (i0 <= q[0] <= i1 and j0 <= q[1] <= j1) or p in inside or q in inside:
                        continue
                    if bf_seg_seg2((i * GN, j * GN), (q[0] * GN, q[1] * GN), a, b) < s2:
                        add |= {p, q}
        inside |= add
    return {j * nx + i for i, j in inside}


def bf_centre(a, b, nx, ny):
    """Cells whose closed square meets segment ab: Liang-Barsky clipping in fractions."""
    out = set()
    h = Fr(GN, 2)
    for j in range(ny):
        for i in range(nx):
            lo, hi = Fr(0), Fr(1)
            ok = True
            for p0, d, mn, mx in ((a[0], b[0] - a[0], i * GN - h, i * GN + h),
                                  (a[1], b[1] - a[1], j * GN - h, j * GN + h)):
                if d == 0:
                    if not mn <= p0 <= mx:
                        ok = False
                    continue
                t1, t2 = Fr(mn - p0, d), Fr(mx - p0, d)
                lo, hi = max(lo, min(t1, t2)), min(hi, max(t1, t2))
            if ok and lo <= hi:
                out.add(j * nx + i)
    return out


def claim_val(v, net):
    return net if v == 0 else (v if v == net else BLOCK)


def grids_of(r):
    """Every value grid [level][layer], then the no-via planes, then the cut planes (lists)."""
    return ([[list(x) for x in lev] for lev in r._grid], [list(p) for p in r.novia_planes],
            [list(p) for p in r.cut_planes])


def hard_of(r):
    return ([[list(x) for x in lev] for lev in r._hard], [list(p) for p in r.hard_novia_planes])


def nm(v):
    return int(round(v * 1e6))


def expected_dists(r, kind, net, w, drill):
    """(claim distance per level in nm, track levels opened), from the spec (18.15)."""
    ct = r._ct
    if ct is None:
        return [nm(w / 2 + m) for m in r.pad_clear], [0]
    k = r.net_settings(net)["cls"]
    c = ct.cls[k]
    cl = c["clearance"]
    h = max(w / 2 + cl, drill / 2 + ct.rules["hole_clearance"]) - cl if kind == "via" else w / 2
    d = [nm(max(h + max(cl, key[2]) + key[1] for key in lv["keys"])) for lv in ct.levels]
    ks = [k] + ([c["fallback"]] if c["fallback"] else [])
    return d, sorted({ct.cls[x]["level"] for x in ks} - {ct.cls[x]["via_level"] for x in ks})


CLASSES = {"Default": {"track": 0.2, "clearance": 0.15, "via_dia": 0.6, "drill": 0.3},
           "Fine": {"track": 0.127, "clearance": 0.127, "via_dia": 0.45, "drill": 0.2,
                    "fallback": "Default"},
           "Power": {"track": 0.5, "clearance": 0.2, "via_dia": 0.8, "drill": 0.4}}
RULES = {"hole_clearance": 0.25, "hole_to_hole": 0.25, "edge_clearance": None}


def make(mode, nl=2, nx=40, ny=30, edge_safe=True, **kw):
    """A router with no edge frame: "legacy" or "class" (CLASSES)."""
    layers = None if nl == 2 else [{}] * nl
    if mode == "legacy":
        extra = {} if layers is None else {"layers": layers}
        r = gridrouter.Router(nx, ny, G, edge_margin=None, **extra, **kw)
    else:
        r = gridrouter.Router(nx, ny, G, classes=CLASSES, rules=RULES, edge_safe=edge_safe,
                              layers=layers, **kw)
    r.on_warning = lambda *a: None
    return r


def random_piece(rng, nx, ny):
    """("segment", layer, x0, y0, x1, y1, w) or ("via", x, y, dia, drill), on the grid, with
    coordinates on a 1 um grid (off the cell centres)."""
    W, H = (nx - 1) * G, (ny - 1) * G
    if rng.random() < 0.3:
        dia = rng.choice([0.45, 0.6, 0.8])
        return ("via", round(rng.uniform(1.0, W - 1.0), 3), round(rng.uniform(1.0, H - 1.0), 3),
                dia, round(dia / 2, 3))
    x0, y0 = rng.uniform(1.0, W - 1.0), rng.uniform(1.0, H - 1.0)
    ang, ln = rng.uniform(0, 2 * math.pi), rng.choice([0.0, rng.uniform(0.05, 2.0)])
    if rng.random() < 0.3:
        ang = rng.choice([0, math.pi / 2, math.pi / 4, math.pi])
    x1 = min(W, max(0.0, x0 + ln * math.cos(ang)))
    y1 = min(H, max(0.0, y0 + ln * math.sin(ang)))
    return ("segment", rng.randrange(2), round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3),
            rng.choice([0.1, 0.127, 0.15, 0.2, 0.25, 0.4]))


def lay(r, net, piece):
    if piece[0] == "via":
        return r.add_fixed_via(net, *piece[1:])
    return r.add_fixed_segment(net, *piece[1:])


def expected_after(r0, r, net, piece, mode):
    """The grids r (= r0 before the piece) must hold after laying piece of net."""
    g, nv, cut = grids_of(r0)
    nl, nx, ny = r._nl, r.NX, r.NY
    if piece[0] == "via":
        a = b = (nm(piece[1]), nm(piece[2]))
        layers, w, drill = range(nl), piece[3], piece[4]
    else:
        a, b = (nm(piece[2]), nm(piece[3])), (nm(piece[4]), nm(piece[5]))
        layers, w, drill = (piece[1],), piece[6], None
    dists, over = expected_dists(r, piece[0], net, w, drill)
    es = r._ct is not None and r._ct.edge_safe
    for lev, s in enumerate(dists):
        cells = bf_claims(a, b, s, nx, ny, es)
        for layer in layers:
            for c in cells:
                g[lev][layer][c] = claim_val(g[lev][layer][c], net)
    if piece[0] == "via":
        if r._ct is None:
            rs = r.r_via_space
            for j in range(ny):
                for i in range(nx):
                    if (i * GN - a[0]) ** 2 + (j * GN - a[1]) ** 2 <= (rs * rs + rs) * GN * GN:
                        nv[0][j * nx + i] = 1
        else:
            for s, (_, d) in enumerate(r._ct.planes):
                for c in bf_claims(a, b, nm(drill / 2 + r._ct.rules["hole_to_hole"] + d / 2),
                                   nx, ny, False):
                    nv[s][c] = 1
    centre = bf_centre(a, b, nx, ny)
    for lev in over:
        for layer in layers:
            for c in centre:
                g[lev][layer][c] = net
    return (g, nv, cut), centre, [(l, c) for l in layers for c in sorted(centre)], a, b


# -- 1. rasterisation ------------------------------------------------------------------------
class Raster(unittest.TestCase):
    def run_cases(self, mode, nl, n, seed, edge_safe=True):
        cells = 0
        for k in range(n):
            rng = rng_for(seed + k)
            r0 = make(mode, nl, edge_safe=edge_safe)
            r = make(mode, nl, edge_safe=edge_safe)
            net = 1
            if mode == "class":
                k1, k2 = rng.choice(sorted(CLASSES)), rng.choice(sorted(CLASSES))
                for x in (r0, r):
                    x.set_net(net, cls=k1)
                    x.set_net(2, cls=k2)
            if rng.random() < 0.7:          # another net's pad and its rings first
                cx, cy = rng.uniform(1.0, 2.9), rng.uniform(1.0, 1.9)
                layers = tuple(range(nl)) if rng.random() < 0.3 else (0,)
                for x in (r0, r):
                    x.add_pad(2, layers, cx, cy, cx - 0.3, cy - 0.2, cx + 0.3, cy + 0.2, 0)
            piece = random_piece(rng, r.NX, r.NY)
            want, centre, ccells, a, b = expected_after(r0, r, net, piece, mode)
            pid = lay(r, net, piece)
            where = "%s nl=%d case %d %r" % (mode, nl, k, piece)
            got = grids_of(r)
            self.assertEqual(got[1], want[1], where + ": no-via planes")
            for lev in range(r._nlev):
                for layer in range(nl):
                    if got[0][lev][layer] != want[0][lev][layer]:
                        bad = [c for c in range(r.NC) if got[0][lev][layer][c] != want[0][lev][layer][c]]
                        self.fail("%s: level %d layer %d cells %s: %r != %r" % (
                            where, lev, layer, [(c % r.NX, c // r.NX) for c in bad[:5]],
                            [got[0][lev][layer][c] for c in bad[:5]],
                            [want[0][lev][layer][c] for c in bad[:5]]))
            self.assertEqual(sorted(r.fixed_cells(pid)), sorted(ccells), where)
            for c in ccells:                # the projection of each centre-line cell's centre
                px, py = r.padcell[net][c]
                p = (Fr(px) * 10 ** 6, Fr(py) * 10 ** 6)
                q = ((c[1] % r.NX) * GN, (c[1] // r.NX) * GN)
                d2 = (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2
                self.assertLessEqual(abs(math.sqrt(d2) - math.sqrt(bf_pt_seg2(q, a, b))), 2, where)
                self.assertLess(bf_pt_seg2(p, a, b), 4, where)      # on the line (1 nm rounding)
            # the hard grids hold the same (a permanent claim)
            self.assertEqual(hard_of(r)[0], got[0], where)
            cells += len(centre)
        STATS.setdefault("raster", []).append((mode, nl, n, cells))

    def test_legacy(self):
        self.run_cases("legacy", 2, max(10, int(60 * SCALE)), 300000)

    def test_class_edge_safe(self):
        self.run_cases("class", 2, max(10, int(60 * SCALE)), 310000)

    def test_class_no_edge_safe(self):
        self.run_cases("class", 2, max(6, int(30 * SCALE)), 320000, edge_safe=False)

    def test_four_layers(self):
        self.run_cases("class", 4, max(4, int(20 * SCALE)), 330000)
        self.run_cases("legacy", 4, max(4, int(20 * SCALE)), 340000)

    def test_unit_cases(self):
        nx, ny = 20, 20
        # a horizontal centre line through cell centres: one row of centre-line cells
        self.assertEqual(gridrouter.centre_cells((GN, GN), (3 * GN, GN), GN, nx, ny),
                         [nx + 1, nx + 2, nx + 3])
        # on a cell border: both rows; a point on a corner: the four cells
        self.assertEqual(gridrouter.centre_cells((GN, GN + GN // 2), (GN, GN + GN // 2), GN, nx, ny),
                         [nx + 1, 2 * nx + 1])
        self.assertEqual(len(gridrouter.centre_cells((GN // 2, GN // 2), (GN // 2, GN // 2), GN,
                                                     nx, ny)), 4)
        # claims: strictly closer than s; a cell at exactly s is free
        got = gridrouter.fixed_cells((5 * GN, 5 * GN), (5 * GN, 5 * GN), [2 * GN], GN, nx, ny)
        self.assertNotIn(5 * nx + 7, got[2 * GN])
        self.assertIn(5 * nx + 6, got[2 * GN])
        # edge_safe: a disc of s = 1 cell claims only its centre, plus the step ends around it
        plain = gridrouter.fixed_cells((5 * GN, 5 * GN), (5 * GN, 5 * GN), [GN], GN, nx, ny)[GN]
        safe = gridrouter.fixed_cells((5 * GN, 5 * GN), (5 * GN, 5 * GN), [GN], GN, nx, ny,
                                      edge_safe=True)[GN]
        self.assertEqual(plain, [5 * nx + 5])
        self.assertEqual(len(safe), 5)      # the diagonal steps between 4-neighbours pass
        #                                     0.71 cells from it; the others 1 cell or more


# -- helpers for routing tests -----------------------------------------------------------------
def pad(r, net, layers, cx, cy, hw=0.15, hh=0.15):
    """Add a pad and return its route_net entry (cells: the pad's centre cells usable by net)."""
    r.add_pad(net, layers, cx, cy, cx - hw, cy - hh, cx + hw, cy + hh, 0)
    nx = r.NX
    cells = []
    for j in range(int((cy - hh) / G) + 1, int((cy + hh) / G) + 1):
        for i in range(int((cx - hw) / G) + 1, int((cx + hw) / G) + 1):
            if cx - hw < i * G < cx + hw and cy - hh < j * G < cy + hh:
                cells += [(l, j * nx + i) for l in layers]
    return (cx, cy, tuple(layers), cells, "%d@%.2f,%.2f" % (net, cx, cy))


def stub_ok(tc, r, net, pid):
    """Every stub of net that ends on a centre-line cell of piece pid starts at the cell
    centre's projection on the centre line (exact to 1 nm) and is perpendicular to it, or
    ends at an end of the line."""
    pc = r._fx.pieces[pid]
    a, b = pc.a, pc.b
    cc = set(r.fixed_cells(pid))
    n = 0
    for layer, x0, y0, x1, y1 in r.stubs.get(net, ()):
        idx = int(round(y1 / G)) * r.NX + int(round(x1 / G))
        if (layer, idx) not in cc:
            continue
        p = (nm(x0), nm(y0))
        q = (nm(x1), nm(y1))
        tc.assertLess(bf_pt_seg2(p, a, b), 2, "the stub does not start on the centre line")
        dx, dy = b[0] - a[0], b[1] - a[1]
        dot = (q[0] - p[0]) * dx + (q[1] - p[1]) * dy
        if p not in (a, b):
            tc.assertLess(abs(dot), 2 * (abs(dx) + abs(dy)) + 1, "the stub is not perpendicular")
        tc.assertAlmostEqual(math.hypot(x1 - x0, y1 - y0),
                             math.sqrt(bf_pt_seg2(q, a, b)) / 1e6, delta=2e-6)
        n += 1
    return n


# -- 2. the exact join ---------------------------------------------------------------------------
class Join(unittest.TestCase):
    def test_slanted_segment(self):
        for mode in ("legacy", "class"):
            r = make(mode, nx=60, ny=50)
            pid = r.add_fixed_segment(1, 0, 1.03, 1.11, 3.47, 2.29, 0.2)
            p1 = pad(r, 1, (0,), 5.0, 4.0)
            r.snapshot()
            groups = r.cluster(1, [p1, pid])
            self.assertEqual(len(groups), 2)
            self.assertEqual(r.route_net(1, "n1", groups, False, 0), [])
            self.assertEqual(r.failed, [])
            self.assertEqual(stub_ok(self, r, 1, pid), 1, mode)
            path = r.log["n1"][0][1]
            self.assertIn(path[-1], set(r.fixed_cells(pid)))
            STATS.setdefault("join", []).append(mode)

    def test_via_and_on_line(self):
        r = make("legacy", nx=60, ny=50)
        v = r.add_fixed_via(1, 1.537, 1.512, 0.6, 0.3)
        p1 = pad(r, 1, (1,), 4.0, 4.0)
        h = r.add_fixed_segment(2, 0, 1.0, 3.5, 3.0, 3.5, 0.2)     # through cell centres
        p2 = pad(r, 2, (0,), 4.5, 1.0)
        r.snapshot()
        r.route_net(1, "n1", r.cluster(1, [v, p1]), False, 0)
        r.route_net(2, "n2", r.cluster(2, [h, p2]), False, 0)
        self.assertEqual(r.failed, [])
        self.assertEqual(stub_ok(self, r, 1, v), 1)
        for layer, x0, y0, x1, y1 in r.stubs[1]:    # a via: the stub runs to its centre
            if (round(x0, 6), round(y0, 6)) == (1.537, 1.512):
                break
        else:
            self.fail("no stub to the via centre: %r" % (r.stubs[1],))
        # net 2 ends on a cell centre of its line: no stub to it
        cc = set(r.fixed_cells(h))
        self.assertTrue(any(c in cc for c in (r.log["n2"][0][1][0], r.log["n2"][0][1][-1])))
        self.assertEqual(stub_ok(self, r, 2, h), 0)


# -- 3. never ripped, never emitted ----------------------------------------------------------
class Permanent(unittest.TestCase):
    def test_rip_and_routes(self):
        r = make("legacy", nx=60, ny=40)
        a, b = pad(r, 1, (0,), 0.8, 2.0), pad(r, 1, (0,), 5.0, 2.0)
        r.snapshot()
        pid = r.add_fixed_segment(2, 0, 3.0, 0.0, 3.0, 3.9, 0.25)      # after the snapshot
        r.block_cells(1, 0, 0, r.NX - 1, r.NY - 1)                     # F.Cu only
        before = grids_of(r), hard_of(r)
        r.rip(2)
        r.rebuild(["nothing"])
        self.assertEqual((grids_of(r), hard_of(r)), before)
        # net 1 must cross the piece's claims: a relaxed search cannot, nothing is ripped
        self.assertEqual(r.route_net(1, "n1", [a, b], False, 0), [])
        self.assertEqual(r.failed, [("n1", b[4])])
        self.assertEqual(r.failures[("n1", b[4])][0], "no_path")
        segs, vias = r.routes()
        self.assertEqual((segs, vias), ([], []))
        # the piece's own net joins it, and routes() holds only that copper
        c = pad(r, 2, (0,), 4.5, 3.6)
        r.route_net(2, "n2", r.cluster(2, [pid, c]), False, 0)
        segs, _ = r.routes()
        self.assertTrue(segs)
        self.assertFalse(any(s[1:5] == (3.0, 0.0, 3.0, 3.9) for s in segs))
        r.rip(2)
        self.assertTrue(all(r.T[0][i] == 2 for l, i in r.fixed_cells(pid)))
        self.assertEqual(r.fixed, [("segment", 2, 0, 3.0, 0.0, 3.0, 3.9, 0.25, None)])


# -- 4. joinable while ringed ------------------------------------------------------------------
class Ringed(unittest.TestCase):
    def ringed(self, mode, after):
        """Net 1's piece from (2.0, 2.03) to (3.6, 2.03); a wide pad of net 2 above it whose ring
        just covers the whole centre line (and beyond its ends), but not the row below it.
        after: the pad is added after the piece (snapshot opens the line again)."""
        r = make(mode, nx=60, ny=40)
        lev = 0 if mode == "legacy" else r._ct.cls[r.net_settings(1)["cls"]]["level"]
        m = r.pad_clear[0] if mode == "legacy" else \
            r._ct.cls[r.net_settings(2)["cls"]]["pad_margin"][lev]
        y1 = 2.0 - m + 0.02                 # the ring reaches y = 2.02, not 2.1
        r.block_cells(1, 0, 0, r.NX - 1, r.NY - 1)

        def ring():
            r.add_pad(2, (0,), 2.8, y1 - 0.15, 1.0, y1 - 0.3, 4.6, y1, 0)
        if not after:
            ring()
        pid = r.add_fixed_segment(1, 0, 2.0, 2.03, 3.6, 2.03, 0.15)
        if after:
            ring()
        line = [i for _, i in r.fixed_cells(pid)]
        if after:                           # the pad's ring holds the line now
            self.assertTrue(all(r._grid[lev][0][i] not in (0, 1) for i in line))
        # without the opening, every centre-line cell would be held by the ring
        r0 = make(mode, nx=60, ny=40)
        r0.add_pad(2, (0,), 2.8, y1 - 0.15, 1.0, y1 - 0.3, 4.6, y1, 0)
        self.assertTrue(all(r0._grid[lev][0][i] == 2 for i in line))
        q = pad(r, 1, (0,), 5.0, 2.6)
        r.snapshot()
        self.assertTrue(all(r._grid[lev][0][i] == 1 for i in line))
        r.route_net(1, "n1", r.cluster(1, [q, pid]), False, 0)
        self.assertEqual(r.failed, [])
        self.assertEqual(r.fallbacks, [])
        self.assertEqual(stub_ok(self, r, 1, pid), 1)
        # net 1 never routes along the line: its path touches one centre-line cell
        path = r.log["n1"][0][1]
        self.assertEqual(sum(c in set(r.fixed_cells(pid)) for c in path), 1)
        # vias: the via level is not opened
        if mode == "class":
            vl = r._ct.cls[r.net_settings(1)["cls"]]["via_level"]
            if vl != lev:
                self.assertTrue(all(r._grid[vl][0][i] not in (0, 1) for i in line))
        STATS.setdefault("ringed", []).append((mode, after, len(line)))

    def test_legacy(self):
        self.ringed("legacy", False)
        self.ringed("legacy", True)

    def test_class(self):
        self.ringed("class", False)
        self.ringed("class", True)


# -- 5. cluster ----------------------------------------------------------------------------------
class Cluster(unittest.TestCase):
    def test_groups(self):
        r = make("class", nx=80, ny=60)
        A = r.add_fixed_segment(1, 0, 1.0, 1.0, 2.0, 1.0, 0.2)
        B = r.add_fixed_segment(1, 0, 2.0, 1.0, 2.0, 2.0, 0.2)       # shares A's end
        C = r.add_fixed_via(1, 2.0, 2.3, 0.6, 0.3)                    # 0.3 from B's end: touches
        D = r.add_fixed_segment(1, 0, 5.0, 1.0, 6.0, 1.0, 0.2)       # floating
        E = r.add_fixed_segment(1, 1, 5.0, 1.4, 6.3, 1.4, 0.2)       # B.Cu: not with D, F
        F = r.add_fixed_segment(1, 0, 5.0, 1.2, 6.0, 1.2, 0.2)       # exactly touches D
        H = r.add_fixed_segment(1, 0, 5.0, 3.0, 6.0, 3.0, 0.2)
        K = r.add_fixed_segment(1, 0, 5.0, 3.200001, 6.0, 3.200001, 0.2)   # 1 nm from H
        P1 = pad(r, 1, (0,), 1.0, 1.0)                               # on A's start
        P2 = pad(r, 1, (0,), 7.0, 5.0)                               # touches nothing
        P3 = list(pad(r, 1, (0, 1), 6.3, 1.4)) + ["extra"]           # E ends on its centre
        items = [P1, P2, A, B, C, D, E, F, H, K, P3]
        groups = r.cluster(1, items)
        labels = [g[4] for g in groups]
        self.assertEqual(labels, [P1[4], P2[4], "fixed 3", P3[4], "fixed 6", "fixed 7"])
        self.assertIs(groups[1], P2)
        self.assertEqual(set(groups[0][3]), set(P1[3]) | set(r.fixed_cells(A)) |
                         set(r.fixed_cells(B)) | set(r.fixed_cells(C)))
        self.assertEqual(groups[0][2], (0, 1))                       # the via is on both layers
        # D and F (exactly touching): pieces only; E with P3: P3's entry, its fields kept
        self.assertEqual(set(groups[2][3]), set(r.fixed_cells(D)) | set(r.fixed_cells(F)))
        self.assertIsInstance(groups[2], tuple)
        self.assertEqual(groups[2][:3], (5.5, 1.0, (0,)))
        self.assertEqual(set(groups[3][3]), set(r.fixed_cells(E)) | set(P3[3]))
        self.assertIsInstance(groups[3], list)
        self.assertEqual(groups[3][4:], [P3[4], "extra"])
        with self.assertRaises(ValueError):
            r.cluster(2, [A])                                        # another net's piece
        with self.assertRaises(ValueError):
            r.cluster(1, [99])
        with self.assertRaises(ValueError):
            r.cluster(1, ["no pad"])
        r.snapshot()
        r.route_net(1, "n1", groups, False, 0)
        self.assertEqual(r.failed, [])
        self.assertEqual(len(r.log["n1"]), len(groups) - 1)
        STATS["cluster"] = (len(items), len(groups))


# -- 6. a fixed escape between fine-pitch pads ---------------------------------------------------
class Escape(unittest.TestCase):
    def test_qfn_escape(self):
        classes = {"Default": {"track": 0.2, "clearance": 0.2, "via_dia": 0.45, "drill": 0.2}}
        rules = {"hole_clearance": 0.2, "hole_to_hole": 0.25, "edge_clearance": 0.2}
        r = gridrouter.Router(80, 60, G, classes=classes, rules=rules)
        r.on_warning = lambda *a: None
        pads = []
        # a row of 0.2 x 0.7 mm pads at 0.4 mm pitch: the rings of a pad's neighbours cover
        # its centre line, so the middle pad (net 13) cannot be left on its own
        for k in range(7):
            cx = 2.0 + 0.4 * k
            box = (cx - 0.1, 1.65, cx + 0.1, 2.35)
            r.add_pad(10 + k, (0,), cx, 2.0, *box, 0)
            pads.append(("U1.%d" % k, 10 + k, (0,), cx, 2.0, box, 0))
        lev = r._ct.cls["Default"]["level"]
        nx = r.NX
        self.assertNotIn(r.T[0][20 * nx + 32], (0, 13))             # the pad's centre is held
        # its fixed escape: 0.15 mm (thinner than the class), from the pad centre out
        pid = r.add_fixed_segment(13, 0, 3.2, 2.0, 3.2, 3.0, 0.15)
        far = (6.5, 5.0, (1,), [(1, 50 * nx + 65)], "J1.1")
        r.add_pad(13, (1,), 6.5, 5.0, 6.35, 4.85, 6.65, 5.15, 0)
        pads.append(("J1.1", 13, (1,), 6.5, 5.0, (6.35, 4.85, 6.65, 5.15), 0))
        r.snapshot()
        self.assertEqual(r._grid[lev][0][20 * nx + 32], 13)         # opened on the track level
        r.route_net(13, "ESC", r.cluster(13, [far, pid]), False, 0)
        self.assertEqual(r.failed, [])
        segs, vias = r.routes(sizes=True)
        self.assertEqual(len(vias), 1)                              # B.Cu pad: one via
        errs = clearance_errors(r, pads, {}, rules, r.NX, r.NY)
        self.assertEqual([e for e in errs if e[0] in ("via-pad", "via-in-pad", "via-via",
                                                       "hole-hole")], [])
        self.assertEqual(errs, [], errs[:3])
        x, y = vias[0][:2]
        d = min(math.hypot(max(b[0] - x, 0, x - b[2]), max(b[1] - y, 0, y - b[3]))
                for _, n, _, _, _, b, _ in pads if n != 13)
        STATS["escape"] = (len(segs), round(d, 3))


# -- 7. base model, planes, reasons, arguments -------------------------------------------------
class BaseModel(unittest.TestCase):
    def scene(self, lock):
        r = make("class", nx=50, ny=40)
        a, b = pad(r, 1, (0,), 0.8, 1.0), pad(r, 1, (0,), 4.0, 1.0)
        r.snapshot()
        r.route_net(1, "n1", [a, b], False, 0)
        if lock:
            r.lock(1)
        r.add_fixed_segment(2, 0, 1.5, 0.6, 2.5, 1.4, 0.2)          # over net 1's track
        r.add_fixed_via(3, 3.0, 1.2, 0.6, 0.3)
        self.assertEqual(r._L.rt_has_base(r._r), 1 if lock else 0)
        return r

    def test_unlock_equals_never_locked(self):
        r1, r2 = self.scene(True), self.scene(False)
        r1.unlock(1)
        self.assertEqual(r1._L.rt_has_base(r1._r), 0)
        self.assertEqual((grids_of(r1), hard_of(r1)), (grids_of(r2), hard_of(r2)))
        for r in (r1, r2):
            r.rip(1)
        self.assertEqual((grids_of(r1), hard_of(r1)), (grids_of(r2), hard_of(r2)))

    def test_snapshot_with_lock(self):
        r1, r2 = self.scene(True), self.scene(False)
        r1.snapshot()
        r2.snapshot()
        self.assertEqual((grids_of(r1), hard_of(r1)), (grids_of(r2), hard_of(r2)))
        self.assertEqual(r1.warnings, [])

    def test_plane_cut_and_split(self):
        # a plane on In1.Cu with a 0.6 mm neck at x = 2.0 .. 2.6: a fixed via of another net
        # in the neck splits it (laid all the same, with a warning)
        nx, ny = 50, 30
        outline = bytearray(nx * ny)
        for j in range(ny):
            for i in range(nx):
                if not (20 <= i <= 26) or 12 <= j <= 17:
                    outline[j * nx + i] = 1
        r = gridrouter.Router(nx, ny, G, edge_margin=None, layers=[
            {}, {"mode": "links", "plane_net": 1, "outline": bytes(outline), "min_neck": 0.0}, {}])
        got = []
        r.on_warning = lambda kind, payload: got.append((kind, payload))
        before = r.plane_pieces()
        self.assertEqual([x[2] for x in before], [1])
        r.add_fixed_segment(1, 1, 0.5, 1.0, 1.5, 1.0, 0.2)           # the plane's own net
        self.assertEqual(sum(r.cut_planes[0]), 0)
        r.add_fixed_via(2, 2.3, 1.5, 0.6, 0.3)
        self.assertEqual([k for k, _ in got], ["plane_split"])
        self.assertEqual(got[0][1]["what"], "add_fixed_via")
        self.assertEqual(r.plane_pieces()[0][2], 2)
        cut = {c for c in range(nx * ny) if r.cut_planes[0][c]}
        a = (nm(2.3), nm(1.5))
        s = nm(0.3 + 0.2)                                            # dia / 2 + clearance
        self.assertEqual(cut, bf_claims(a, a, s, nx, ny, False))
        r.add_fixed_segment(3, 1, 4.0, 0.5, 4.0, 2.5, 0.2)          # away from the neck
        self.assertEqual(len(got), 1)
        self.assertTrue(r.cut_planes[0][15 * nx + 40])
        r.add_fixed_segment(3, 0, 4.0, 0.5, 4.0, 2.5, 0.2)          # F.Cu: no cut on In1.Cu
        self.assertEqual(len(got), 1)

    def test_failure_reason_and_arguments(self):
        r = make("legacy", nx=50, ny=40)
        pid = r.add_fixed_segment(1, 0, 1.0, 1.0, 3.0, 1.0, 0.3)
        a = (4.0, 3.0, (0,), [(0, 30 * r.NX + 40)], "A")
        b = (2.0, 1.0, (0,), [(0, 10 * r.NX + 20)], "B")            # a cell of net 1's line
        r.snapshot()
        r.route_net(2, "n2", [a, b], False, 0)
        self.assertEqual(r.failures[("n2", "B")][0], "target_blocked")
        self.assertIn("fixed copper (net 1)", r.failures[("n2", "B")][1])
        bad = [("add_fixed_segment", (0, 0, 1, 1, 2, 1, 0.2)),
               ("add_fixed_segment", (1, 2, 1, 1, 2, 1, 0.2)),
               ("add_fixed_segment", (1, 0, 1, 1, 2, 1, 0)),
               ("add_fixed_segment", (1, 0, -0.5, 1, 2, 1, 0.2)),
               ("add_fixed_segment", (1, 0, 1, 1, 9.0, 1, 0.2)),
               ("add_fixed_segment", (1, True, 1, 1, 2, 1, 0.2)),
               ("add_fixed_via", (1, 1, 1, 0.3, 0.3)),
               ("add_fixed_via", (1, 1, float("nan"), 0.6, 0.3)),
               ("add_fixed_via", (BLOCK, 1, 1, 0.6, 0.3))]
        g = grids_of(r)
        for name, args in bad:
            with self.assertRaises(ValueError, msg=repr(args)):
                getattr(r, name)(*args)
        self.assertEqual(grids_of(r), g)
        self.assertEqual(len(r.fixed), 1)
        with self.assertRaises(ValueError):
            r.fixed_cells(1)
        r.lock(1)
        with self.assertRaises(gridrouter.RouterError):
            r.add_fixed_via(1, 2.0, 2.0, 0.6, 0.3)
        del pid


# -- 8. recording --------------------------------------------------------------------------------
class Recording(unittest.TestCase):
    def test_round_trip(self):
        from gridrouter import recorder
        from gridrouter import tracefile as tf
        from gridrouter.recorder import Recorder, TracedRouter
        d = tempfile.mkdtemp(prefix="gridrouter-fixed-")
        path = os.path.join(d, "fixed.grtrace")
        r = TracedRouter(60, 40, G, classes=CLASSES, rules=RULES, check=True)
        r.on_warning = lambda *a: None
        r.set_net(1, cls="Fine")
        v0 = r.add_fixed_via(1, 1.0, 1.0, 0.45, 0.2)                # before attach
        rec = Recorder(path, major=2)
        rec.attach(r)
        s1 = r.add_fixed_segment(1, 0, 1.0, 1.0, 3.0, 2.0, 0.127)
        s2 = r.add_fixed_segment(2, 1, 4.0, 1.0, 4.0, 3.0, 0.3)
        p = pad(r, 1, (1,), 5.0, 3.5)
        r.snapshot()
        r.route_net(1, "n1", r.cluster(1, [v0, s1, p]), False, 0)
        rec.close()
        tr = tf.read_trace(path)
        self.assertEqual(tr.errors, [])
        self.assertEqual(tf.check(tr), [])
        st = tf.replay(tr)
        self.assertEqual(st.fixed, r.fixed)
        fx = [c.data for c in tr.chunks if c.tag == "FIXD"]
        self.assertEqual([(x.piece, x.kind, x.layer, x.cls) for x in fx],
                         [(0, 1, -1, r._ct.names.index("Fine")), (1, 0, 0, r._ct.names.index("Fine")),
                          (2, 0, 1, r._ct.names.index("Default"))])
        tags = [c.tag for c in tr.chunks]
        self.assertLess(tags.index("NSET"), tags.index("FIXD"))     # the attach order
        self.assertEqual(r.failed, [])
        self.assertEqual(sorted(x[:5] for x in st.stubs[1]), sorted(r.stubs[1]))
        del s2
        # format 1.0 refuses fixed copper: at attach, and per call (nothing laid)
        r1 = TracedRouter(30, 30, G)
        rec1 = Recorder(os.path.join(d, "v1.grtrace"))
        rec1.attach(r1)
        g = grids_of(r1)
        for call in (lambda: r1.add_fixed_segment(1, 0, 1, 1, 2, 1, 0.2),
                     lambda: r1.add_fixed_via(1, 1, 1, 0.6, 0.3)):
            with self.assertRaises(ValueError) as cm:
                call()
            self.assertIn("major=2", str(cm.exception))
        self.assertEqual((r1.fixed, grids_of(r1)), ([], g))
        rec1.close()
        self.assertNotIn("FIXD", [c.tag for c in tf.read_trace(os.path.join(d, "v1.grtrace")).chunks])
        r2 = TracedRouter(30, 30, G)
        r2.add_fixed_via(1, 1.0, 1.0, 0.6, 0.3)
        self.assertEqual(recorder.format_major(r2), 2)
        rec2 = Recorder(os.path.join(d, "v1b.grtrace"))
        with self.assertRaises(ValueError) as cm:
            rec2.attach(r2)
        self.assertIn("fixed copper", str(cm.exception))
        rec2._w.close()
        # the same calls without a recorder give the same grids as a Router
        r3 = gridrouter.Router(60, 40, G, classes=CLASSES, rules=RULES)
        r3.set_net(1, cls="Fine")
        r3.add_fixed_via(1, 1.0, 1.0, 0.45, 0.2)
        r3.add_fixed_segment(1, 0, 1.0, 1.0, 3.0, 2.0, 0.127)
        r3.add_fixed_segment(2, 1, 4.0, 1.0, 4.0, 3.0, 0.3)
        r4 = TracedRouter(60, 40, G, classes=CLASSES, rules=RULES)
        r4.set_net(1, cls="Fine")
        r4.add_fixed_via(1, 1.0, 1.0, 0.45, 0.2)
        r4.add_fixed_segment(1, 0, 1.0, 1.0, 3.0, 2.0, 0.127)
        r4.add_fixed_segment(2, 1, 4.0, 1.0, 4.0, 3.0, 0.3)
        self.assertEqual(grids_of(r3), grids_of(r4))

    def test_check_warnings(self):
        from gridrouter import tracefile as tf
        import test_trace as tt
        f = tt.sample_fields2()
        d = tempfile.mkdtemp(prefix="gridrouter-fixed-")
        good = dict(net=3, kind=0, layer=0, cls=-1, piece=0, x0=0.1, y0=0.1, x1=0.3, y1=0.1,
                    width=0.2, drill=0.0)

        def trace(extra):
            path = os.path.join(d, "c.grtrace")
            w = tf.TraceWriter(path, major=2)
            w.chunk("RUN ", tf.pack("RUN ", f["RUN "], 2))
            for tag, fields in extra:
                w.chunk(tag, tf.pack(tag, fields, 2))
            w.close()
            return tf.read_trace(path)
        clean = trace([("FIXD", good), ("FIXD", dict(good, piece=1, kind=1, layer=-1, drill=0.1))])
        self.assertEqual(tf.check(clean), [])
        self.assertEqual(tf.replay(clean).fixed,
                         [("segment", 3, 0, 0.1, 0.1, 0.3, 0.1, 0.2, None),
                          ("via", 3, None, 0.1, 0.1, 0.3, 0.1, 0.2, 0.1)])
        cases = [(dict(good, net=0), "net 0 outside"), (dict(good, piece=4), "piece 4, expected 0"),
                 (dict(good, layer=3), "segment layer 3 outside"),
                 (dict(good, kind=1, layer=-1, drill=0.3), "via drill 0.3"),
                 (dict(good, kind=1, layer=0, drill=0.1), "via layer 0, not -1"),
                 (dict(good, kind=2), "unknown kind 2"), (dict(good, width=0.0), "width 0"),
                 (dict(good, cls=0), "class 0 outside")]
        for fields, want in cases:
            self.assertIn(want, "\n".join(tf.check(trace([("FIXD", fields)]))), want)
        # inside a route_net
        rnb = dict(f["RNB "], route_id=0)
        got = "\n".join(tf.check(trace([("RNB ", rnb), ("FIXD", good)])))
        self.assertIn("inside route_net", got)


def tearDownModule():
    for k, v in sorted(STATS.items()):
        print("  %s: %s" % (k, v))


if __name__ == "__main__":
    unittest.main()
