# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Links layers and planes (README "Links layers and planes").

1. rt_plane_split against a Python flood fill and a brute-force distance per cell: random
   outlines, random cuts (discs, rectangles, committed paths and vias of other nets), random
   necks and random candidate discs (some with a base); the counts at every level before and
   after and the answer.  1b. The neck test against a brute-force continuous shrink of the
   exact copper (planes.py's check): necks, pockets, KA-1's pocket, random via fields.  The cut
   planes after snapshot / rip against a router that never laid the ripped copper.
2. rt_links_mask against tests/ref_router_ml.py's links_masks (brute force).
3. rt_search_ml with links_mask, seeds and via bans against tests/ref_router_ml.py on random
   N-layer boards (the scenes of test_search_ml.py).
4. The router: a link that would split a plane (banned, searched again, then the links
   layers masked out), link_retries, a link over link_max, a neck (a via that leaves the
   plane joined only below min_neck), a via that splits the plane (route_net, drop_to_plane
   and add_via), areas, use_links, the links report and rip, the baseline warning, the
   layer keys' checks, cell_mask.
5. Recording: PLNE and the SRCH links fields read back, check() clean, replay; a major-1
   recorder refuses a router with links layers.

Run: python3 tests/test_links.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import array
import math
import os
import tempfile
import unittest

from common import SCALE, gridrouter, rng_for
import ref_router_ml as ref_ml
import test_search_ml as tsm

G = 0.1
L1 = "In1.Cu"


# -- 1. rt_plane_split against a flood fill ---------------------------------------------------
def py_components(nx, ny, s):
    seen = bytearray(len(s))
    n = 0
    for k in range(len(s)):
        if not s[k] or seen[k]:
            continue
        n += 1
        seen[k] = 1
        st = [k]
        while st:
            c = st.pop()
            i, j = c % nx, c // nx
            for a, b in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)):
                if 0 <= a < nx and 0 <= b < ny:
                    m = b * nx + a
                    if s[m] and not seen[m]:
                        seen[m] = 1
                        st.append(m)
    return n


def py_d2(nx, ny, s, cap):
    """Squared distance in cells from each cell of s to the nearest cell not in s (the
    grid's outside included), brute force, capped at cap (0 off s)."""
    R = 1
    while R * R < cap:
        R += 1
    out = [0] * len(s)
    for k in range(len(s)):
        if not s[k]:
            continue
        i, j = k % nx, k // nx
        best = cap
        for dy in range(-R, R + 1):
            for dx in range(-R, R + 1):
                q = dx * dx + dy * dy
                if q >= best:
                    continue
                a, b = i + dx, j + dy
                if not (0 <= a < nx and 0 <= b < ny) or not s[b * nx + a]:
                    best = q
        out[k] = best
    return out


def py_levels(nx, ny, s, lo2, hi2):
    """(raw, levels): pieces of the cells s, and [pieces of the cells of s at squared
    distance >= v from every other cell, for v = hi2 down to lo2] (no levels: [])."""
    raw = py_components(nx, ny, s)
    if not hi2:
        return raw, []
    d2 = py_d2(nx, ny, s, hi2)
    return raw, [py_components(nx, ny, bytes(1 if s[k] and d2[k] >= v else 0
                                             for k in range(len(s))))
                 for v in range(hi2, lo2 - 1, -1)]


def py_counts(nx, ny, s, pl):
    """(raw, eroded) as rt_plane_split reports them: eroded the most pieces at any level of
    pl's neck test (raw without one)."""
    raw, lev = py_levels(nx, ny, s, pl["neck_lo2"], pl["neck_hi2"])
    return raw, max(lev) if lev else raw


def random_outline(rng, nx, ny):
    out = bytearray(nx * ny)
    for _ in range(rng.randint(1, 4)):
        i0, j0 = rng.randrange(nx), rng.randrange(ny)
        i1, j1 = min(nx - 1, i0 + rng.randint(3, nx)), min(ny - 1, j0 + rng.randint(3, ny))
        for j in range(j0, j1 + 1):
            for i in range(i0, i1 + 1):
                out[j * nx + i] = 1
    if rng.random() < 0.3:                  # a hole
        i0, j0 = rng.randrange(nx), rng.randrange(ny)
        for j in range(j0, min(ny, j0 + rng.randint(1, 6))):
            for i in range(i0, min(nx, i0 + rng.randint(1, 6))):
                out[j * nx + i] = 0
    return bytes(out)


def plane_cells(r, p=0):
    pl = r._lk.planes[p]
    cut = bytes(r.cut_planes[p])
    return bytearray(1 if o and not c else 0 for o, c in zip(pl["outline"], cut))


class PlaneSplit(unittest.TestCase):
    def check_queries(self, rng, r, where, n):
        nx, ny = r.NX, r.NY
        pl = r._lk.planes[0]
        for q in range(n):
            s = plane_cells(r)
            k = rng.choice([0, 1, 1, 2, 3, 6])
            idx = [rng.randrange(r.NC) for _ in range(k)]
            rad = [rng.randint(0, 6) for _ in range(k)]
            nb = rng.randint(0, k) if rng.random() < 0.4 else 0     # the base: "now" too

            def clear(lo, hi):
                for c, rr in zip(idx[lo:hi], rad[lo:hi]):
                    i, j = c % nx, c // nx
                    for dx, dy in gridrouter.disc(rr):
                        if 0 <= i + dx < nx and 0 <= j + dy < ny:
                            s[(j + dy) * nx + i + dx] = 0
            clear(0, nb)
            before = py_levels(nx, ny, s, pl["neck_lo2"], pl["neck_hi2"])
            clear(nb, k)
            after = py_levels(nx, ny, s, pl["neck_lo2"], pl["neck_hi2"])
            split, out = r._plane_test(pl, idx, rad, base=nb)
            w = "%s query %d idx %r rad %r base %d" % (where, q, idx, rad, nb)
            most = lambda c: max(c[1]) if c[1] else c[0]
            self.assertEqual(out, [before[0], most(before), after[0], most(after)], w)
            self.assertEqual(split, after[0] > before[0] or
                             any(x > y for x, y in zip(after[1], before[1])), w)

    def test_against_flood_fill(self):
        L = None
        for sc in range(max(6, int(40 * SCALE))):
            rng = rng_for(81000 + sc)
            nx, ny = rng.randint(12, 34), rng.randint(10, 26)
            neck = rng.choice([0.0, 0.0, 0.3, 0.5, 0.8, 1.0])
            r = gridrouter.Router(nx, ny, G, edge_margin=None, layers=[
                {}, {"mode": "links", "plane_net": 1, "outline": random_outline(rng, nx, ny),
                     "min_neck": neck}])
            r.on_warning = lambda kind, payload: None
            L = r._L
            where = "scene %d (%dx%d neck %g)" % (sc, nx, ny, neck)
            self.check_queries(rng, r, where, 4)
            for step in range(6):
                x = rng.random()
                if x < 0.4:                 # a disc cut (any net but the plane's)
                    gridrouter._check(L.rt_cut_disc(r._r, rng.randint(2, 5), 0, rng.randrange(nx),
                                                    rng.randrange(ny), rng.randint(0, 5)))
                elif x < 0.6:               # a permanent rectangle (a pad)
                    i0, j0 = rng.randrange(nx), rng.randrange(ny)
                    gridrouter._check(L.rt_cut_rect(r._r, 0, i0, j0, i0 + rng.randint(0, 5),
                                                    j0 + rng.randint(0, 5)))
                elif x < 0.8:               # a via of another net
                    r.add_via(rng.randint(2, 5), rng.randrange(nx), rng.randrange(ny),
                              rng.choice([0, 1]))
                else:                       # a committed path on the plane's layer
                    path = tsm.random_path_ml(rng, nx, ny, gridrouter.make_dirs(False),
                                              rng.randint(2, 25), 2)
                    r.commit(rng.randint(2, 5), path, rng.random() < 0.3, rng.choice([0, 1]))
                self.check_queries(rng, r, "%s step %d" % (where, step), 2)
            self.assertEqual(r.plane_pieces(), [(1, 1) + py_counts(nx, ny, plane_cells(r),
                                                                    r._lk.planes[0])])

    def test_rip_restores_the_cut(self):
        for sc in range(max(4, int(20 * SCALE))):
            rng = rng_for(82000 + sc)
            nx, ny = rng.randint(15, 40), rng.randint(12, 30)
            spec = [{}, {"mode": "links", "plane_net": 1, "min_neck": 0.5}]
            dirs = gridrouter.make_dirs(False)
            ops = [(n, tsm.random_path_ml(rng, nx, ny, dirs, rng.randint(2, 30), 2),
                    rng.random() < 0.3, rng.choice([0, 1])) for n in (2, 3, 2, 3, 4)]
            a = gridrouter.Router(nx, ny, G, edge_margin=None, layers=spec)
            b = gridrouter.Router(nx, ny, G, edge_margin=None, layers=spec)
            for r in (a, b):
                r.on_warning = lambda kind, payload: None
                r.add_via(5, nx // 2, ny // 2, 0)
                r.snapshot()
            for op in ops:
                a.commit(*op)
                if op[0] != 3:
                    b.commit(*op)
            a.rip(3)
            self.assertEqual(bytes(a.cut_planes[0]), bytes(b.cut_planes[0]), "scene %d" % sc)
            self.assertEqual(a.plane_pieces(), b.plane_pieces())


# -- 1b. the neck test against a continuous shrink (planes.py) ----------------------------------
STEP = 0.01             # mm: the reference's sample step


def shrink_field(box, discs, s, step=STEP):
    """The reference: planes.py's check on exact copper.  The copper is the rectangle box
    (x0, y0, x1, y1) mm less the discs [(x, y, r)] mm; f = the distance of each sample point
    (x0 + i * step, y0 + j * step) to the non-copper, capped at s + 0.4.  Returns (f, nxs,
    nys)."""
    x0, y0, x1, y1 = box
    nxs, nys = int(round((x1 - x0) / step)) + 1, int(round((y1 - y0) / step)) + 1
    cap = s + 0.4
    f = [min(cap, i * step, (nxs - 1 - i) * step, j * step, (nys - 1 - j) * step)
         for j in range(nys) for i in range(nxs)]
    for zx, zy, r in discs:
        reach = r + cap
        i0, i1 = max(0, int((zx - reach - x0) / step)), min(nxs - 1, int((zx + reach - x0) / step) + 1)
        j0, j1 = max(0, int((zy - reach - y0) / step)), min(nys - 1, int((zy + reach - y0) / step) + 1)
        for j in range(j0, j1 + 1):
            dy = y0 + j * step - zy
            row = j * nxs
            for i in range(i0, i1 + 1):
                v = math.hypot(x0 + i * step - zx, dy) - r
                if v < f[row + i]:
                    f[row + i] = v
    return f, nxs, nys


def shrink_pieces(f, nxs, nys, s):
    """The pieces of the copper shrunk by s: [(m, seed)] for each 4-connected piece of the
    samples with f >= s, its largest f (its inscribed radius) and that sample, largest m
    first."""
    seen = bytearray(len(f))
    out = []
    for k in range(len(f)):
        if seen[k] or f[k] < s:
            continue
        seen[k] = 1
        st, best = [k], k
        while st:
            c = st.pop()
            if f[c] > f[best]:
                best = c
            i, j = c % nxs, c // nxs
            for q in ((c - 1) if i else -1, (c + 1) if i < nxs - 1 else -1,
                      (c - nxs) if j else -1, (c + nxs) if j < nys - 1 else -1):
                if q >= 0 and not seen[q] and f[q] >= s:
                    seen[q] = 1
                    st.append(q)
        out.append((f[best], best))
    return sorted(out, key=lambda p: -p[0])


def joins(f, nxs, nys, a, b, t):
    """True if samples a and b are 4-connected through samples with f >= t."""
    seen = {a}
    st = [a]
    while st:
        c = st.pop()
        if c == b:
            return True
        i, j = c % nxs, c // nxs
        for q in ((c - 1) if i else -1, (c + 1) if i < nxs - 1 else -1,
                  (c - nxs) if j else -1, (c + nxs) if j < nys - 1 else -1):
            if q >= 0 and q not in seen and f[q] >= t:
                seen.add(q)
                st.append(q)
    return False


def saddle(f, nxs, nys, a, b, lo, hi):
    """The highest level (within 1 um, between lo and hi) at which samples a and b are still
    joined: the neck level between their pieces (bisection)."""
    while hi - lo > 1e-3 * 1e-3:
        mid = (lo + hi) / 2
        if joins(f, nxs, nys, a, b, mid):
            lo = mid
        else:
            hi = mid
    return lo


def neck_band(r, pl):
    """hi - lo in mm of plane pl of router r (README "The neck test"): sqrt(2) G + G / 2 +
    G / sqrt(2) + e."""
    G = r.G
    e = max([gridrouter._disc_overshoot_nm(rho, gridrouter._nm(mm), gridrouter._nm(G)) / 1e6
             for rho, mm in pl["discs"]] + [pl["slack"]])
    return math.sqrt(2) * G + G / 2 + G / math.sqrt(2) + e


def via_scene(G, box, vias, antipad, grid=None):
    """A router with a plane (net 1) on layer 1 of mode "none", outline box, min_neck 1 mm,
    and a via of net 2 at each cell (i, j) of vias (antipad mm)."""
    gx, gy = grid or (box[2] + 0.3, box[3] + 0.3)
    nx, ny = int(round(gx / G)) + 1, int(round(gy / G)) + 1
    x0, y0, x1, y1 = box
    r = gridrouter.Router(nx, ny, G, edge_margin=None, layers=[
        {}, {"mode": "none", "plane_net": 1, "min_neck": 1.0, "antipad": antipad,
             "outline": [[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]]}, {}])
    r.on_warning = lambda kind, payload: None
    for i, j in vias:
        r.add_via(2, i, j, 0)
    return r


class NeckVsShrink(unittest.TestCase):
    """The neck test against planes.py's check on the exact copper (a rectangle less via
    antipads), computed on a sample grid of STEP mm: whenever the copper shrunk by min_neck / 2
    is in more than one piece, the router counts more than one piece at some level, except
    within the band README "The neck test" leaves open (a piece whose inscribed radius m and
    neck level sigma differ by at most hi - lo)."""

    def test_levels(self):
        """neck_levels against the formulas of README "The neck test" (floating point), and
        rt_set_plane's argument checks."""
        self.assertEqual(gridrouter.neck_levels(0.0, 0.05, [(7, 0.35)]), (0, 0))
        for G, mn, discs, slack in ((0.05, 1.0, [(7, 0.35)], 0.0), (0.05, 1.0, [(4, 0.1905)], 0.0),
                                    (0.1, 1.0, [(4, 0.4)], 0.0), (0.05, 0.6, [(7, 0.35)], 0.03),
                                    (0.025, 1.0, [(14, 0.35), (8, 0.2)], 0.0)):
            lo2, hi2 = gridrouter.neck_levels(mn, G, discs, slack)
            e = slack
            for rho, mm in discs:
                n = max(a * a + b * b for a in range(rho + 1) for b in range(rho + 1)
                        if a * a + b * b <= rho * rho + rho)
                e = max(e, math.sqrt(n) * G - mm)
            lo = mn / 2 - e - G / math.sqrt(2)
            hi = mn / 2 + math.sqrt(2) * G + G / 2
            w = "G %g min_neck %g %r" % (G, mn, discs)
            self.assertEqual(lo2, max(1, math.ceil((lo / G) ** 2)), w)
            self.assertEqual(hi2, math.ceil((hi / G) ** 2), w)
        self.assertEqual(gridrouter.neck_levels(1.0, 0.05, [(7, 0.35)]), (82, 142))
        r = via_scene(0.05, (0.2, 0.2, 2.0, 2.0), [], 0.35)
        self.assertEqual((r._lk.planes[0]["neck_lo2"], r._lk.planes[0]["neck_hi2"]),
                         gridrouter.neck_levels(1.0, 0.05, r._lk.planes[0]["discs"],
                                                r._lk.planes[0]["slack"]))
        L = r._L
        # lo2 > hi2, levels without lo2, a negative level, beyond RT_MAXNECK2 (2 * 8192^2),
        # more than RT_MAXNECKLEV (65536) levels
        for lo2, hi2 in ((5, 3), (0, 4), (-1, 0), (1, 2 * 8192 * 8192 + 1), (1, 70000)):
            self.assertNotEqual(L.rt_set_plane(r._r, 0, None, lo2, hi2), 0, (lo2, hi2))
        self.assertEqual(L.rt_set_plane(r._r, 0, None, 0, 0), 0)
        self.assertEqual(L.rt_set_plane(r._r, 0, None, 3, 3), 0)

    def judge(self, G, box, vias, antipad, where):
        """(reference pieces, router's raw pieces, its most pieces at a level, allowed miss):
        a miss (the shrink in pieces, the router counting one) is allowed only when every
        piece but the largest has m - sigma <= hi - lo."""
        r = via_scene(G, box, vias, antipad)
        pl = r._lk.planes[0]
        (_, _, raw, most), = r.plane_pieces()
        f, nxs, nys = shrink_field(box, [(i * G, j * G, antipad) for i, j in vias], 0.5)
        pieces = shrink_pieces(f, nxs, nys, 0.5)
        band = neck_band(r, pl)
        allowed = False
        if len(pieces) > 1 and raw == 1 and most == 1:
            top = pieces[0][1]
            sig = [(m, saddle(f, nxs, nys, k, top, -1.0, 0.5)) for m, k in pieces[1:]]
            allowed = all(m - sg <= band for m, sg in sig)
            self.assertTrue(allowed, "%s: %d pieces after the shrink (m, sigma) %r, the router "
                            "one (band %.3f mm)" % (where, len(pieces), sig, band))
        # the what-if agrees with the plane laid: the same vias as a candidate on a clean plane
        r0 = via_scene(G, box, [], antipad)
        p0 = r0._lk.planes[0]
        split, out = r0._plane_test(p0, [j * r0.NX + i for i, j in vias],
                                    [r0._cut_via_r(p0, None)] * len(vias))
        self.assertEqual((out[2], out[3]), (raw, most), where)
        self.assertEqual(split, raw > 1 or most > 1, where)
        return len(pieces), raw, most, allowed

    def wall(self, G, gap_mm):
        """A wall of vias across a 4 x 4.4 mm plane at x = 2.2 mm, every 0.5 mm, with one
        opening: two vias gap_mm apart (centre to centre) around y = 2.2 mm."""
        c = int(round(2.2 / G))
        h = int(round(gap_mm / 2 / G))
        step = int(round(0.5 / G))
        vias = [(c, c - h), (c, c + h)]
        j = c - h - step
        while j >= 0:
            vias.append((c, j))
            j -= step
        j = c + h + step
        while j * G <= 4.9:
            vias.append((c, j))
            j += step
        return (0.2, 0.2, 4.2, 4.6), vias

    def test_necks(self):
        """A neck just under 1 mm splits the shrunk copper: the router counts two pieces.  One
        just over 1 mm does not; the router may still count two (it is within the band), and
        one wider than 2 hi + 2 G does not split in the router either."""
        for G, cases in ((0.05, ((1.6, 0.31, 2), (1.6, 0.29, 1), (2.0, 0.3, 1))),
                         (0.1, ((1.6, 0.31, 2), (2.2, 0.3, 1)))):
            for gap, ap, ref_n in cases:
                box, vias = self.wall(G, gap)
                where = "G %g, neck %.2f mm" % (G, gap - 2 * ap)
                n, raw, most, _ = self.judge(G, box, vias, ap, where)
                self.assertEqual((n, raw), (ref_n, 1), where)
                if ref_n == 2:
                    self.assertGreater(most, 1, where)
                r = via_scene(G, box, vias, ap)
                hi = math.sqrt(r._lk.planes[0]["neck_hi2"]) * G
                if (gap - 2 * ap) / 2 > hi + G:     # clearly wider than the band: one piece
                    self.assertEqual(most, 1, where)
                if gap > 1.9:
                    self.assertGreater((gap - 2 * ap) / 2, hi + G, where)

    def test_pockets(self):
        """Four vias round a pocket, joined to the rest of the plane only through gaps far
        under 1 mm: a pocket whose inscribed radius is just over 0.5 mm is a second piece after
        the shrink, and the router counts it; just under, the shrink leaves none (the router
        may still count it, within the band); far under, the router counts none."""
        box = (0.2, 0.2, 5.0, 5.0)
        for G, k, cases in ((0.05, 12, ((0.52, 2), (0.48, 1), (0.30, 1))),
                            (0.1, 6, ((0.52, 2), (0.30, 1)))):
            c = int(round(2.6 / G))
            vias = [(c + dx, c + dy) for dx in (-k, k) for dy in (-k, k)]
            rc = math.sqrt(2) * k * G       # pocket centre to via centre
            for m, ref_n in cases:
                ap = round(rc - m, 6)
                where = "G %g, pocket radius %.2f mm (antipad %.4f)" % (G, m, ap)
                n, raw, most, allowed = self.judge(G, box, vias, ap, where)
                self.assertEqual((n, raw), (ref_n, 1), where)
                if ref_n == 2:
                    self.assertGreater(most, 1, where)
                r = via_scene(G, box, vias, ap)
                pl = r._lk.planes[0]
                # no cell of the pocket reaches the lowest level (a cell's distance is at
                # most its true one + sqrt(2) G): the router counts it nowhere
                if m + math.sqrt(2) * G < math.sqrt(pl["neck_lo2"]) * G:
                    self.assertEqual(most, 1, where)
                elif G == 0.05 and m == 0.30:
                    self.fail("%s: levels %d .. %d" % (where, pl["neck_lo2"], pl["neck_hi2"]))
                if G == 0.05 and m == 0.52:     # M8's single erosion (11 cells) missed it
                    old = (int(1.0 / G + 1e-9) + 3) // 2
                    self.assertEqual(py_levels(r.NX, r.NY, plane_cells(r), old * old,
                                               old * old)[1], [1], where)

    def test_ka1_pocket(self):
        """KA-1 (M11): through vias near U2 (KiCad knocked them out of the planes at 0.35 mm;
        the four nearest, moved by (-122.5, -87.0) mm) left a pocket of inscribed radius
        0.547 mm whose neck level is 0.455 mm: planes.py found it as a second piece after its
        0.5 mm shrink.  With the antipad KiCad used, the router counts it.  With the 0.425 mm
        antipad the driver gave the router then (via 0.225 mm + the zone's 0.2 mm), the
        model's own copper has no such pocket: a larger antipad than KiCad's hides pockets."""
        G = 0.05
        pts = [(3.2, 2.05), (1.65, 1.6), (2.25, 3.1), (2.25, 3.7)]
        vias = [(int(round(x / G)), int(round(y / G))) for x, y in pts]
        box = (0.2, 0.2, 4.6, 5.1)
        n, raw, most, allowed = self.judge(G, box, vias, 0.35, "KA-1 pocket")
        self.assertEqual((n, raw), (2, 1))
        self.assertGreater(most, 1)
        for ap, inside in ((0.35, True), (0.425, False)):
            f, nxs, nys = shrink_field(box, [(i * G, j * G, ap) for i, j in vias], 0.5)
            x0, y0 = box[:2]                # the pocket's centre: (124.814, 89.204) on KA-1
            k = int(round((89.204 - 87.0 - y0) / STEP)) * nxs + int(round((124.814 - 122.5 - x0) / STEP))
            self.assertEqual(f[k] >= 0.5, inside, ap)

    def test_random(self):
        """Random via fields: whenever the shrunk copper is in pieces, the router counts more
        than one, or every extra piece lies within the band (judge)."""
        stats = dict(scenes=0, split=0, caught=0, in_band=0, over=0)
        for sc in range(max(6, int(40 * SCALE))):
            rng = rng_for(85000 + sc)
            G = rng.choice([0.05, 0.05, 0.1])
            ap = rng.choice([0.2, 0.25, 0.3, 0.35, 0.4, 0.45])
            box = (0.2, 0.2, 4.0, 3.6)
            vias = sorted({(rng.randint(int(1.2 / G), int(3.0 / G)),
                            rng.randint(int(1.2 / G), int(2.6 / G)))
                           for _ in range(rng.randint(2, 6))})
            n, raw, most, allowed = self.judge(G, box, vias, ap, "scene %d" % sc)
            stats["scenes"] += 1
            if n > 1:
                stats["split"] += 1
                stats["caught"] += raw > 1 or most > 1
                stats["in_band"] += allowed
            elif most > 1:
                stats["over"] += 1
        print("\n  neck test against the shrink: %r" % stats)


# -- 2. rt_links_mask ---------------------------------------------------------------------
class LinksMask(unittest.TestCase):
    def test_against_brute_force(self):
        for sc in range(max(6, int(40 * SCALE))):
            rng = rng_for(83000 + sc)
            nx, ny, nl = rng.randint(5, 60), rng.randint(5, 50), rng.randint(2, 4)
            ref_ml.configure(nx, ny, nl=nl)
            r = gridrouter.Router._new_ml(nx, ny, nl, 2)
            layer = rng.randrange(nl)
            area = random_outline(rng, nx, ny) if rng.random() < 0.7 else b"\x01" * (nx * ny)
            r2 = rng.choice([0, 1, 2, 8, 30, 200, 5000, (1 << 31) - 1])
            r._links_area(layer, area, r2)
            ref_ml.LINKS = {layer: (area, r2)}
            for q in range(4):
                seed = sorted({rng.randrange(nx * ny) for _ in range(rng.choice([0, 1, 2, 5]))})
                want = ref_ml.links_masks(1 << layer, seed)[layer]
                got = r._links_mask(layer, seed)
                self.assertEqual({k for k in range(nx * ny) if got[k]}, want,
                                 "scene %d query %d r2 %d seeds %r" % (sc, q, r2, seed))


# -- 3. links searches against the oracle --------------------------------------------------------
class LinksSearchVsOracle(unittest.TestCase):
    def test_random(self):
        stats = dict(searches=0, found=0, masked=0, vbanned=0, links_used=0)
        n_scenes = max(6, int(60 * SCALE))
        for sc in range(n_scenes):
            rng = rng_for(84000 + sc)
            nl = rng.choice([2, 3, 4])
            nlev = rng.randint(2, 3)
            strict = rng.random() < 0.3
            cfg = tsm.random_config(rng, nl, nlev, strict)
            nx, ny = rng.randint(25, 60), rng.randint(20, 45)
            pm, cs = tsm.make_ml_pair(nx, ny, cfg)
            cr = cs.r
            links = {}
            for layer in range(nl):
                if cfg["mode"][layer] != "none" and rng.random() < 0.6:
                    area = random_outline(rng, nx, ny) if rng.random() < 0.7 else \
                        b"\x01" * (nx * ny)
                    r2 = rng.choice([4, 25, 100, 400, 3000])
                    cr._links_area(layer, area, r2)
                    links[layer] = (area, r2)
            ref_ml.LINKS = dict(links)
            n_nets = rng.randint(2, 6)
            dirs = gridrouter.make_dirs(strict)
            tsm.apply_ml(pm, cs, tsm.random_scene(rng, nx, ny, dirs, n_nets, nl))
            for qn in range(15):
                net, src, tgt, q = tsm.random_query(rng, nx, ny, n_nets, pm, nl, nlev, True)
                lm = 0
                for layer in links:
                    if rng.random() < 0.7:
                        lm |= 1 << layer
                cells = [c for _, c in sorted(src | tgt)]
                seed = sorted(set(rng.sample(cells, min(len(cells), rng.randint(0, 6)))))
                if rng.random() < 0.3:
                    seed = sorted(set(seed) | {rng.randrange(nx * ny) for _ in range(3)})
                vban = set()
                if rng.random() < 0.5:
                    for _ in range(rng.randint(1, 3)):
                        i, j = rng.randrange(nx), rng.randrange(ny)
                        vban.update(b * nx + a for a in range(i, min(nx, i + 12))
                                    for b in range(j, min(ny, j + 4)))
                vban = sorted(vban)
                a = pm.search(net, src, tgt, False, goal=q["goal"], max_cost=q.get("max_cost"),
                              via_goal=q["via_goal"], relax=q["relax"], level=q["level"],
                              via_level=q["via_level"], max_expand=q.get("max_expand", 0),
                              no_via=q["no_via"], via_cost=q.get("via_cost"),
                              layer_mask=q.get("layer_mask"), ban=q["ban"], links_mask=lm,
                              seed=seed, vban=vban)
                b = cr._search_ml(net, src, tgt, level=q["level"], via_level=q["via_level"],
                                  goal=q["goal"], max_cost=q.get("max_cost"),
                                  max_expand=q.get("max_expand", 0), via_goal=q["via_goal"],
                                  relax=q["relax"], no_via=q["no_via"],
                                  via_cost=q.get("via_cost"), layer_mask=q.get("layer_mask"),
                                  ban=q["ban"], links_mask=lm, seed=seed, vban=vban)
                w = "scene %d search %d %r links %#x seeds %r" % (sc, qn, q, lm, seed)
                self.assertEqual((a, pm.last_cost, pm.last_expanded, pm.last_status),
                                 (b, cr.last_cost, cr.last_expanded, cr.last_status), w)
                stats["searches"] += 1
                stats["masked"] += bool(lm)
                stats["vbanned"] += bool(vban)
                if a[0] is not None:
                    stats["found"] += 1
                    stats["links_used"] += any(l in links and lm >> l & 1 for l, _ in a[0])
                    if rng.random() < 0.3:
                        tsm.commit_both(pm, cs, net, a[0], rng.random() < 0.3, 0)
        print("\n  links searches: %r" % stats)
        self.assertGreater(stats["links_used"], 0)
        self.assertGreater(stats["found"], stats["searches"] // 10)

    def test_arguments(self):
        r = gridrouter.Router._new_ml(20, 20, 3, 2)
        with self.assertRaises(gridrouter.RouterError):      # no area on layer 1
            r._search_ml(1, [(0, 0)], [(0, 5)], links_mask=2, seed=[0])
        r._links_area(1, None, 25)
        with self.assertRaises(gridrouter.RouterError):      # a bit beyond the layers
            r._search_ml(1, [(0, 0)], [(0, 5)], links_mask=8, seed=[0])
        with self.assertRaises(gridrouter.RouterError):
            r._search_ml(1, [(0, 0)], [(0, 5)], links_mask=2, seed=[400])
        with self.assertRaises(gridrouter.RouterError):
            r._search_ml(1, [(0, 0)], [(0, 5)], vban=[-1])
        self.assertIsNotNone(r._search_ml(1, [(0, 0)], [(0, 5)], links_mask=2, seed=[0])[0])


# -- 4. the router -----------------------------------------------------------------------------
NX, NY = 60, 50
# two blocks joined by a 2 mm bridge (rows 15 to 34, columns 24 to 35)
BRIDGE = [[(0, 0), (2.5, 0), (2.5, 4.9), (0, 4.9)], [(3.5, 0), (5.9, 0), (5.9, 4.9), (3.5, 4.9)],
          [(2.4, 1.5), (3.6, 1.5), (3.6, 3.5), (2.4, 3.5)]]


def pad(r, net, layers, cx, cy, hw=0.1):
    r.add_pad(net, layers, cx, cy, cx - hw, cy - hw, cx + hw, cy + hw, 0)
    i, j = int(round(cx / G)), int(round(cy / G))
    return (cx, cy, layers, [(layers[0], j * r.NX + i)], "P%.1f_%.1f" % (cx, cy))


def count_searches(r):
    n = [0]
    orig = r.search

    def search(*a, **k):
        n[0] += 1
        return orig(*a, **k)
    r.search = search
    return n


def bridge_router(wall=True, link_retries=4, **plane):
    l1 = dict({"mode": "links", "plane_net": 1, "outline": BRIDGE, "link_max": 5.0}, **plane)
    r = gridrouter.Router(NX, NY, G, edge_margin=None, layers=[{}, l1, {}],
                          link_retries=link_retries)
    r.on_warning = lambda kind, payload: None
    if wall:                                # layer 0 closed from row 12 to row 38
        r.block_cells(0, 0, 12, NX - 1, 38)
    return r


class Router(unittest.TestCase):
    def test_split_retry_then_masked(self):
        """The straight way down crosses the bridge on the links layer and would cut it in
        two: refused, banned and searched again, then searched with the links layers masked
        out (layer 2).  link_retries sets how many refused searches come first."""
        for retries, searches in ((4, 6), (0, 2)):
            r = bridge_router(link_retries=retries)
            self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])
            a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
            r.snapshot()
            n = count_searches(r)
            self.assertEqual(r.route_net(2, "N2", [a, b], False, 0), [])
            self.assertEqual((r.failed, n[0]), ([], searches))
            self.assertEqual({l for l, _ in r.log["N2"][0][1]}, {0, 2})
            self.assertEqual(r.links, [])
            self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])
            self.assertEqual(r.warnings, [])
        # without the plane the same net takes the links layer
        r = gridrouter.Router(NX, NY, G, edge_margin=None,
                              layers=[{}, {"mode": "links", "link_max": 5.0}, {}])
        r.block_cells(0, 0, 12, NX - 1, 38)
        a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
        self.assertEqual(r.route_net(2, "N2", [a, b], False, 0), [])
        self.assertEqual(len(r.links), 1)
        name, net, layer, length, ends = r.links[0]
        self.assertEqual((name, net, layer), ("N2", 2, 1))
        self.assertAlmostEqual(length, G * abs(ends[1][1] - ends[0][1]))

    def test_link_too_long(self):
        for link_max, ok in ((1.6, False), (3.0, True)):
            r = gridrouter.Router(NX, NY, G, edge_margin=None,
                                  layers=[{}, {"mode": "links", "link_max": link_max}])
            r.block_cells(0, 0, 12, NX - 1, 38)
            a, b = pad(r, 2, (0,), 3.0, 1.0), pad(r, 2, (0,), 3.0, 4.0)
            r.snapshot()
            r.route_net(2, "N2", [a, b], False, 0)
            if ok:
                self.assertEqual(r.failed, [])
                self.assertTrue(r.links and all(x[3] <= link_max + 1e-9 for x in r.links))
            else:
                self.assertEqual(r.failed, [("N2", "P3.0_4.0")])
                reason, detail = r.failure_reasons()[0]
                self.assertEqual(reason, "link_too_long")
                self.assertIn("then no path with the links layers masked out", detail)
                self.assertEqual(r.links, [])

    def test_links_mask_bounds_the_run(self):
        """Pads 3 mm apart, link_max 1 mm: the links masks around the two pads do not meet,
        so no search reaches the other pad on the links layer (no refusal)."""
        r = gridrouter.Router(NX, NY, G, edge_margin=None,
                              layers=[{}, {"mode": "links", "link_max": 1.0}])
        r.block_cells(0, 0, 12, NX - 1, 38)
        a, b = pad(r, 2, (0,), 3.0, 1.0), pad(r, 2, (0,), 3.0, 4.0)
        r.route_net(2, "N2", [a, b], False, 0)
        self.assertEqual(r.failed, [("N2", "P3.0_4.0")])
        self.assertNotIn(r.failure_reasons()[0][0], ("link_too_long", "link_split"))

    def test_neck_and_forced_via(self):
        """A via in the middle of the bridge leaves two strips of 0.4 mm: still one piece,
        but two after the 1 mm neck test.  add_via lays it with a plane_split warning."""
        r = bridge_router(wall=False)
        pl = r._lk.planes[0]
        split, out = r._plane_test(pl, [25 * NX + 30], [r._cut_via_r(pl, None)])
        self.assertEqual((split, out), (True, [1, 1, 1, 2]))
        r.add_via(4, 30, 25, 0)
        self.assertEqual(r.warnings, [("plane_split", {
            "what": "add_via", "net": 4, "layer": L1, "plane_net": 1, "raw": (1, 1),
            "eroded": (1, 2)})])
        self.assertEqual(r.plane_pieces(), [(1, 1, 1, 2)])
        # the plane's own net cuts nothing
        r2 = bridge_router(wall=False)
        r2.add_via(1, 30, 25, 0)
        self.assertEqual((r2.warnings, r2.plane_pieces()), ([], [(1, 1, 1, 1)]))
        # min_neck 0: no neck test
        r3 = bridge_router(wall=False, min_neck=0.0)
        r3.add_via(4, 30, 25, 0)
        self.assertEqual((r3.warnings, r3.plane_pieces()), ([], [(1, 1, 1, 1)]))

    def test_via_row_splits(self):
        """A row of vias of another net across the bridge: each laid with a warning once it
        splits the plane, raw."""
        r = bridge_router(wall=False, min_neck=0.0)
        for j in range(15, 36, 4):
            r.add_via(4, 30, j, 0)
        self.assertEqual(r.plane_pieces(), [(1, 1, 2, 2)])
        self.assertTrue(r.warnings)
        self.assertTrue(all(k == "plane_split" for k, _ in r.warnings))

    def test_drop_avoids_a_splitting_via(self):
        r = bridge_router(wall=False)
        d = pad(r, 3, (0,), 3.0, 2.5)
        r.snapshot()
        joined = set()
        self.assertTrue(r.drop_to_plane(3, "N3", d, joined))
        self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])
        (v,), = r.vias.values()
        self.assertNotEqual(v, (30, 25))
        self.assertEqual(r.warnings, [])

    def test_route_net_via_split(self):
        """The net must change from layer 0 to layer 2 next to the bridge: a via at the
        bridge would split the plane; route_net puts it elsewhere."""
        r = bridge_router(wall=False, link_retries=8)
        a, b = pad(r, 5, (0,), 3.0, 2.5), pad(r, 5, (2,), 3.0, 2.0)
        r.snapshot()
        self.assertEqual(r.route_net(5, "N5", [a, b], False, 0), [])
        self.assertEqual(r.failed, [])
        self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])
        # without retries the first refusal masks the links layers (no help for a via)
        r = bridge_router(wall=False, link_retries=0)
        a, b = pad(r, 5, (0,), 3.0, 2.5), pad(r, 5, (2,), 3.0, 2.0)
        r.route_net(5, "N5", [a, b], False, 0)
        self.assertEqual(r.failure_reasons()[0][0], "via_split")

    def test_areas(self):
        area = [[(0, 0), (5.9, 0), (5.9, 1.95), (0, 1.95)], [(0, 3.05), (5.9, 3.05), (5.9, 4.9),
                                                             (0, 4.9)]]
        r = gridrouter.Router(NX, NY, G, edge_margin=None, layers=[
            {}, {"mode": "links", "link_max": 5.0, "areas": area}, {}])
        mask = gridrouter.cell_mask(area, NX, NY, G)
        r.block_cells(0, 0, 12, NX - 1, 38)
        a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
        self.assertEqual(r.route_net(2, "N2", [a, b], False, 0), [])
        path = r.log["N2"][0][1]
        self.assertTrue(all(mask[i] for l, i in path if l == 1))
        self.assertIn(2, {l for l, _ in path})

    def test_use_links(self):
        r = gridrouter.Router(NX, NY, G, edge_margin=None,
                              layers=[{}, {"mode": "links", "link_max": 5.0}, {}])
        r.block_cells(0, 0, 12, NX - 1, 38)
        self.assertEqual(r.net_settings(2)["use_links"], True)
        r.set_net(2, use_links=False)
        self.assertEqual(r.net_settings(2)["use_links"], False)
        a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
        self.assertEqual(r.route_net(2, "N2", [a, b], False, 0), [])
        self.assertNotIn(1, {l for l, _ in r.log["N2"][0][1]})
        self.assertEqual(r.links, [])
        r.set_net(2, use_links=True)
        self.assertEqual(r._netopts, {})
        with self.assertRaises(ValueError):
            r.set_net(2, use_links=1)
        plain = gridrouter.Router(20, 20, G)
        with self.assertRaises(ValueError):
            plain.set_net(2, use_links=False)

    def test_links_report_and_rip(self):
        r = gridrouter.Router(NX, NY, G, edge_margin=None,
                              layers=[{}, {"mode": "links", "link_max": 5.0}, {}])
        r.block_cells(0, 0, 12, NX - 1, 38)
        r.snapshot()
        a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
        c, d = pad(r, 3, (0,), 1.0, 0.6), pad(r, 3, (0,), 1.0, 4.4)
        r.route_net(2, "N2", [a, b], False, 0)
        r.route_net(3, "N3", [c, d], False, 0)
        self.assertEqual([(x[0], x[1], x[2]) for x in r.links], [("N2", 2, 1), ("N3", 3, 1)])
        r.rip(2)
        self.assertEqual([x[0] for x in r.links], ["N3"])
        r.commit(4, [(1, 5 * NX + 50), (1, 6 * NX + 50), (1, 7 * NX + 50)], False, 0)
        self.assertEqual(r.links[-1][:3], (None, 4, 1))
        self.assertAlmostEqual(r.links[-1][3], 0.2)

    def test_baseline_warning(self):
        two = [[(0, 0), (2.0, 0), (2.0, 4.9), (0, 4.9)], [(4.0, 0), (5.9, 0), (5.9, 4.9),
                                                          (4.0, 4.9)]]
        r = gridrouter.Router(NX, NY, G, edge_margin=None, layers=[
            {}, {"mode": "links", "plane_net": 1, "outline": two}, {}])
        r.on_warning = lambda kind, payload: None
        a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
        r.route_net(2, "N2", [a, b], False, 0)
        r.route_net(2, "N2b", [a, b], False, 0)
        self.assertEqual(r.warnings, [("plane_baseline", {
            "layer": L1, "net": 1, "raw": 2, "eroded": 2, "min_neck": 1.0})])

    def test_layer_keys(self):
        for bad in ({"plane_net": 1}, {"link_max": 2.0}, {"mode": "none", "link_max": 2.0},
                    {"mode": "none", "outline": BRIDGE},
                    {"mode": "links", "min_neck": 1.0}, {"mode": "links", "link_max": -1.0},
                    {"mode": "links", "plane_net": 0}, {"mode": "links", "areas": [[(0, 0)]],
                                                        "outline": b"\x01"}):
            with self.assertRaises((ValueError, TypeError), msg=repr(bad)):
                gridrouter.Router(20, 20, G, layers=[{}, bad])
        with self.assertRaises(ValueError):
            gridrouter.Router(20, 20, G, link_retries=-1)
        with self.assertRaises(ValueError):     # antipad per class needs classes
            gridrouter.Router(20, 20, G, layers=[{}, {"mode": "links", "plane_net": 1,
                                                      "antipad": {"x": 0.5}}])
        r = gridrouter.Router(20, 20, G)
        self.assertIsNone(r._lk)
        self.assertEqual((r.links, r.plane_pieces(), r.cut_planes), ([], [], []))
        r = gridrouter.Router(20, 20, G, layers=[{}, {"mode": "links"}])
        self.assertEqual((r._lk.link_max, r._lk.planes), ({1: 3.0}, []))

    def test_cell_mask(self):
        m = gridrouter.cell_mask([[(0.0, 0.0), (0.5, 0.0), (0.5, 0.3), (0.0, 0.3)]], 10, 8, G)
        want = bytes(1 if i < 5 and j < 3 else 0 for j in range(8) for i in range(10))
        self.assertEqual(m, want)
        self.assertEqual(gridrouter.cell_mask(None, 3, 2, G), b"\x01" * 6)
        self.assertEqual(gridrouter.cell_mask(b"\x00\x05", 2, 1, G), b"\x00\x01")
        with self.assertRaises(ValueError):
            gridrouter.cell_mask(b"\x00", 2, 1, G)

    def test_classes(self):
        """With net classes the cut radii and the antipad come from each class."""
        classes = {"default": {"track": 0.2, "clearance": 0.2, "via_dia": 0.6, "drill": 0.3},
                   "pwr": {"track": 0.5, "clearance": 0.3, "via_dia": 0.8, "drill": 0.4}}
        r = gridrouter.Router(NX, NY, G, edge_margin=None, classes=classes, layers=[
            {}, {"mode": "links", "plane_net": 1, "outline": BRIDGE, "antipad": {"pwr": 0.7}},
            {}])
        pl = r._lk.planes[0]
        self.assertEqual(pl["antipad_mm"]["pwr"], 0.7)
        self.assertGreater(pl["track"]["pwr"], pl["track"]["default"])
        self.assertGreaterEqual(pl["via"]["pwr"], pl["via"]["default"])
        r.on_warning = lambda kind, payload: None
        d = pad(r, 3, (0,), 3.0, 2.5)
        r.set_net(3, cls="pwr")
        self.assertTrue(r.drop_to_plane(3, "N3", d, set()))
        self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])


class NonePlane(unittest.TestCase):
    """A plane on a layer of mode "none" (nothing routes on it): vias are checked against it
    as on a links layer; a none layer without plane_net is as before."""

    @staticmethod
    def router(plane=True, cls=gridrouter.Router, **kw):
        l1 = {"mode": "none", "plane_net": 1, "outline": BRIDGE} if plane else {"mode": "none"}
        r = cls(NX, NY, G, edge_margin=None, layers=[{}, l1, {}], **kw)
        r.on_warning = lambda kind, payload: None
        return r

    def test_route_net_and_drop(self):
        """The via between layer 0 and layer 2 goes on the bridge without the plane; with it
        the via is put where the plane stays in one piece, by route_net and drop_to_plane."""
        free = {}
        for plane in (False, True):
            for retries in (4, 0):
                r = self.router(plane, link_retries=retries)
                a, b = pad(r, 5, (0,), 3.0, 2.5), pad(r, 5, (2,), 3.0, 2.0)
                r.snapshot()
                self.assertEqual(r.route_net(5, "N5", [a, b], False, 0), [])
                self.assertEqual((r.failed, r.warnings), ([], []))
                (v,), = r.vias.values()
                if not plane:
                    free[retries] = v
                    self.assertTrue(24 <= v[0] <= 35 and 15 <= v[1] <= 34, v)   # on the bridge
                    self.assertEqual((r._lk, r.cut_planes, r.plane_pieces()), (None, [], []))
                else:
                    self.assertNotEqual(v, free[retries])
                    self.assertEqual(r.plane_pieces(), [(1, 1, 1, 1)])
                    self.assertEqual(r._lk.bits, 0)             # no links layer
        for plane in (False, True):
            r = self.router(plane)
            d = pad(r, 3, (0,), 3.0, 2.5)
            r.snapshot()
            self.assertTrue(r.drop_to_plane(3, "N3", d, set()))
            (v,), = r.vias.values()
            if plane:
                self.assertEqual((r.plane_pieces(), r.warnings), ([(1, 1, 1, 1)], []))
                self.assertNotEqual(v, (24, 25))
            else:
                self.assertEqual(v, (24, 25))

    def test_forced_vias_warn(self):
        """add_via and add_fixed_via lay a via that splits the plane, with a warning; a none
        layer without a plane gives none."""
        for what, lay in (("add_via", lambda r: r.add_via(4, 30, 25, 0)),
                          ("add_fixed_via", lambda r: r.add_fixed_via(4, 3.0, 2.5, 0.6, 0.3))):
            r = self.router()
            lay(r)
            self.assertEqual(r.warnings, [("plane_split", {
                "what": what, "net": 4, "layer": L1, "plane_net": 1, "raw": (1, 1),
                "eroded": (1, 2)})])
            self.assertEqual(r.plane_pieces(), [(1, 1, 1, 2)])
            r = self.router(plane=False)
            lay(r)
            self.assertEqual((r.warnings, r.plane_pieces()), ([], []))

    def test_recording(self):
        from gridrouter.recorder import Recorder, TracedRouter, format_major
        from gridrouter import tracefile as tf
        fd, path = tempfile.mkstemp(suffix=".grtrace")
        os.close(fd)
        try:
            r = self.router(cls=TracedRouter, check=True)
            self.assertEqual(format_major(r), 2)
            with Recorder(path, major=2) as rec:
                rec.attach(r)
                a, b = pad(r, 5, (0,), 3.0, 2.5), pad(r, 5, (2,), 3.0, 2.0)
                d = pad(r, 3, (0,), 1.0, 0.5)
                r.snapshot()
                r.route_net(5, "N5", [a, b], False, 0)
                r.drop_to_plane(3, "N3", d, set())
                r.add_via(4, 30, 25, 0)
            tr = tf.read_trace(path)
            self.assertEqual(tr.errors, [])
            self.assertEqual(tf.check(tr), [])
            st = tf.replay(tr)
            (e,), = [st.planes.entries]
            pl = r._lk.planes[0]
            self.assertEqual((e.layer, e.plane_net, e.eflags), (1, 1, 2))
            self.assertEqual(e.outline, pl["outline"])
            self.assertEqual(st.vias, {n: set(v) for n, v in r.vias.items() if v})
        finally:
            os.remove(path)


# -- 5. recording ------------------------------------------------------------------------------
class Recording(unittest.TestCase):
    def test_plne_round_trip(self):
        from gridrouter import recorder
        from gridrouter.recorder import Recorder, TracedRouter
        from gridrouter import tracefile as tf
        fd, path = tempfile.mkstemp(suffix=".grtrace")
        os.close(fd)
        try:
            r = TracedRouter(NX, NY, G, edge_margin=None, check=True, link_retries=2, layers=[
                {}, {"mode": "links", "plane_net": 1, "outline": BRIDGE, "link_max": 5.0}, {}])
            r.on_warning = lambda kind, payload: None
            two = TracedRouter(20, 20, G, layers=[{}, {"mode": "links", "plane_net": 1}])
            rec1 = Recorder(path + ".v1")
            with self.assertRaises(ValueError) as cm:
                rec1.attach(two)
            rec1._w.close()
            self.assertIn("major=2", str(cm.exception))
            self.assertEqual(tf.read_trace(path + ".v1").chunks, [])     # nothing written
            self.assertEqual(recorder.format_major(two), 2)
            rec = Recorder(path, major=2)
            rec.attach(r)
            r.set_net(7, use_links=False)
            r.block_cells(0, 0, 12, NX - 1, 38)
            a, b = pad(r, 2, (0,), 3.0, 0.6), pad(r, 2, (0,), 3.0, 4.4)
            r.snapshot()
            r.route_net(2, "N2", [a, b], False, 0)
            d = pad(r, 3, (0,), 1.0, 0.5)
            r.drop_to_plane(3, "N3", d, set())
            rec.close()
            tr = tf.read_trace(path)
            self.assertEqual(tr.errors, [])
            self.assertEqual(tf.check(tr), [])
            st = tf.replay(tr)
            self.assertEqual(st.no_links, {7})
            self.assertEqual(st.planes.link_retries, 2)
            (e,), = [st.planes.entries]
            pl = r._lk.planes[0]
            self.assertEqual((e.layer, e.plane_net, e.eflags), (1, 1, 3))
            self.assertEqual((e.outline, e.area), (pl["outline"], r._lk.area[1]))
            self.assertEqual((e.cut_track, e.cut_via), ([pl["track"][False], pl["track"][True]],
                                                       [pl["via"][None]] * 2))
            self.assertEqual((e.link_r2, e.neck_lo2, e.neck_hi2, e.link_max),
                             (r._lk.r2[1], pl["neck_lo2"], pl["neck_hi2"], 5.0))
            self.assertTrue(0 < e.neck_lo2 <= e.neck_hi2)
            srch = [c.data for c in tr.chunks if c.tag == "SRCH"]
            self.assertTrue(all(s.fixed_len == 152 for s in srch))
            self.assertGreater(len(srch), 2)
            self.assertTrue(any(s.nban for s in srch))          # a refused link was banned
            self.assertTrue(any(s.layer_mask == 0b101 for s in srch))   # links masked out
            self.assertTrue(all(s.links_mask in (0, 2) for s in srch))
            self.assertTrue(any(s.nseed for s in srch))
            tags = [c.tag for c in tr.chunks]
            self.assertLess(tags.index("PLNE"), tags.index("NSET"))
        finally:
            for p in (path, path + ".v1"):
                if os.path.exists(p):
                    os.remove(p)


if __name__ == "__main__":
    unittest.main()
