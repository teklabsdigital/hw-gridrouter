"""Net classes: Router(classes=..., rules=...) (RQ-3, RQ-4).

1. R(s) and edge_safe: clearance_radius against a brute-force count of the cells closer
   than s (and of the grid edges that pass closer than s), and the two cases of the brief
   (1.0 cells: 0, edge_safe 1; 3.6 cells: 3, edge_safe 4).
2. class_table: the legacy constants from a two-class table with equal clearances
   (merge_levels=True, edge_safe=False); level dedupe; the 8-level and 8-plane limits; the
   argument checks.
3. That table reproduces tests/ref_router.py end to end (route_board with rip-up): every
   grid, edge, stub, via, log, failure and rip after every net.
4. Random class tables against tests/ref_router_ml.py (class mode) at 2 and 4 layers:
   every grid level, every no-via plane, the bookkeeping, log, failures, rips and
   fallbacks after every net, then a rebuild.
5. An exact geometric clearance check (in mm, 1 nm tolerance) of routes(sizes=True) on
   random class boards with edge_safe on: track-track, track-via, via-via (copper, hole to
   copper, hole to hole), track-pad, via-pad (other nets, and the no-via zone of every pad
   for every net) and the board edge.
6. Fallback: without allow_fallback a net is laid at its class's width or fails with
   no_path "at class <name> width <w> mm"; with it, the fallback is laid and reported.
7. drop_to_plane in class mode never puts a via in an SMD pad's zone; add_pad(allow_vias=True).
8. The per-size no-via planes come back after a rip; the 2-level calls map onto the class
   levels (claim_rect, claim_disc, block_cells, owners, path_free).

Run: python3 tests/test_classes.py
"""
import math
import unittest

from common import gridrouter, ref, grids, bookkeeping, first_diff, rng_for, SCALE
from test_ripup import make_board, route_board, setup_board
from test_layers import make_board_ml, random_layers, bookkeeping_ml
import ref_router_ml as ref_ml

STATS = {}
LEGACY = {"thin": {"track": 0.2, "clearance": 0.15, "via_dia": 0.6, "drill": 0.3},
          "wide": {"track": 0.5, "clearance": 0.15, "via_dia": 0.6, "drill": 0.3,
                   "fallback": "thin"}}
LEGACY_RULES = {"hole_clearance": 0.25, "hole_to_hole": 0.5, "via_pad_dist": 0.0,
                "edge_clearance": 0.3}


# -- 1. R(s) --------------------------------------------------------------------------------------
def brute_radius(s, g, edge_safe):
    """(tight, spec): tight is the smallest r whose disc (dx^2 + dy^2 <= r^2 + r) holds
    every cell centre closer than s; spec is R(s), the smallest r with r^2 + r >=
    ceil((s/g)^2) - 1 (never below tight).  edge_safe: spec raised until the disc also holds
    an end of every 8-direction grid edge that passes closer than s."""
    q = s / g
    n = int(q) + 3
    need = max([dx * dx + dy * dy for dx in range(-n, n + 1) for dy in range(-n, n + 1)
                if math.hypot(dx, dy) < q - 1e-9] + [0])
    tight = 0
    while tight * tight + tight < need:
        tight += 1
    r = 0
    while r * r + r < math.ceil(q * q - 1e-9) - 1:
        r += 1
    if not edge_safe:
        return tight, r

    def seg_dist(ax, ay, bx, by):
        vx, vy = bx - ax, by - ay
        t = max(0.0, min(1.0, -(ax * vx + ay * vy) / (vx * vx + vy * vy)))
        return math.hypot(ax + t * vx, ay + t * vy)
    while True:
        lim, bad = r * r + r, False
        for a in range(-n, n + 1):
            for b in range(-n, n + 1):
                for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
                    c, d = a + dx, b + dy
                    if a * a + b * b > lim and c * c + d * d > lim and \
                            seg_dist(a, b, c, d) < q - 1e-9:
                        bad = True
        if not bad:
            return tight, r
        r += 1


class Radius(unittest.TestCase):
    def test_brief_cases(self):
        self.assertEqual(gridrouter.clearance_radius(0.10, 0.1), 0)
        self.assertEqual(gridrouter.clearance_radius(0.10, 0.1, edge_safe=True), 1)
        self.assertEqual(gridrouter.clearance_radius(0.36, 0.1), 3)
        self.assertEqual(gridrouter.clearance_radius(0.36, 0.1, edge_safe=True), 4)
        # the legacy radii: 0.35 mm -> 3, 0.5 -> 5, 0.55 -> 5, 0.7 -> 7, 0.75 -> 7, 0.8 -> 8
        for s, r in ((0.35, 3), (0.5, 5), (0.55, 5), (0.7, 7), (0.75, 7), (0.8, 8)):
            self.assertEqual(gridrouter.clearance_radius(s, 0.1), r, s)
        self.assertEqual(gridrouter.clearance_radius(0.0, 0.1), 0)
        with self.assertRaises(ValueError):
            gridrouter.clearance_radius(30.0, 0.1)          # more than 255 cells

    def test_against_brute_force(self):
        rng = rng_for(91000)
        n = 0
        for _ in range(max(40, int(200 * SCALE))):
            g = rng.choice([0.1, 0.05, 0.127, 0.0635])
            s = round(rng.uniform(0.01, 1.2), 4)
            if abs(round((s / g) ** 2) - (s / g) ** 2) < 1e-6:
                continue                    # an exact square: float brute force can't tell
            for es in (False, True):
                tight, spec = brute_radius(s, g, es)
                got = gridrouter.clearance_radius(s, g, es)
                self.assertEqual(got, spec, "s=%g g=%g edge_safe=%s" % (s, g, es))
                self.assertGreaterEqual(got, tight)
                n += 1
        STATS["radius"] = n


# -- 2. class_table -------------------------------------------------------------------------------
class Table(unittest.TestCase):
    def test_legacy_constants(self):
        ct = gridrouter.class_table(LEGACY, LEGACY_RULES, 0.1, edge_safe=False, merge_levels=True)
        self.assertEqual(ct.nlev, 2)
        self.assertEqual(ct.nplanes, 1)
        t, w = ct.cls["thin"], ct.cls["wide"]
        self.assertEqual((t["rad_track"], w["rad_track"], t["rad_via"]), ([3, 5], [5, 7], [5, 7]))
        self.assertEqual(t["rad_space"], [8])
        self.assertEqual(t["pad_margin"], [0.3, 0.5])
        self.assertEqual(ct.zone, [0.4])
        self.assertEqual(ct.edge, [0.45, 0.65])
        self.assertEqual(ct.default, "thin")        # no "Default": the first class

    def test_dedupe_and_limits(self):
        # two widths with the same clearance: 2 track keys, 1 via key -> 3 levels (no merge),
        # or 2 with merge_levels
        ct = gridrouter.class_table(LEGACY, LEGACY_RULES, 0.1)
        self.assertEqual(ct.nlev, 3)
        self.assertEqual(ct.cls["thin"]["via_level"], ct.cls["wide"]["via_level"])
        # identical classes under two names: one level pair
        same = {"Default": dict(LEGACY["thin"]), "B": dict(LEGACY["thin"])}
        ct = gridrouter.class_table(same, LEGACY_RULES)
        self.assertEqual(ct.default, "Default")
        self.assertEqual((ct.cls["B"]["level"], ct.cls["Default"]["level"]), (0, 0))
        self.assertEqual(ct.nlev, 2)
        # 9 track widths -> more than 8 levels
        many = {"c%d" % k: {"track": 0.1 + 0.05 * k, "clearance": 0.1, "via_dia": 0.6,
                            "drill": 0.3} for k in range(9)}
        with self.assertRaises(ValueError):
            gridrouter.class_table(many)
        # 9 via sizes -> more than 8 planes
        vias = {"c%d" % k: {"track": 0.2, "clearance": 0.1, "via_dia": 0.5 + 0.05 * k,
                            "drill": 0.3} for k in range(9)}
        with self.assertRaises(ValueError):
            gridrouter.class_table(vias)

    def test_argument_checks(self):
        bad = [{}, {"a": {"track": 0.2}}, {"a": {"track": 0.2, "clearance": 0.1, "via_dia": 0.3,
                                                  "drill": 0.3}},
               {"a": {"track": -1, "clearance": 0.1, "via_dia": 0.6, "drill": 0.3}},
               {"a": {"track": 0.2, "clearance": 0.1, "via_dia": 0.6, "drill": 0.3,
                      "fallback": "a"}},
               {"a": {"track": 0.2, "clearance": 0.1, "via_dia": 0.6, "drill": 0.3, "x": 1}}]
        for c in bad:
            with self.assertRaises(ValueError, msg=repr(c)):
                gridrouter.class_table(c)
        with self.assertRaises(ValueError):
            gridrouter.class_table(LEGACY, {"nope": 1})
        with self.assertRaises(ValueError):
            gridrouter.Router(20, 20, rules=LEGACY_RULES)         # rules need classes
        with self.assertRaises(ValueError):
            gridrouter.Router(20, 20, merge_levels=True)
        r = gridrouter.Router(20, 20)
        with self.assertRaises(ValueError):
            r.set_net(1, cls="thin")                             # no class table
        with self.assertRaises(ValueError):
            r.commit(1, [(0, 25)], False, 0, cls="thin")
        r = gridrouter.Router(40, 30, classes=LEGACY)
        with self.assertRaises(ValueError):
            r.set_net(1, cls="nope")
        with self.assertRaises(ValueError):
            r.set_net(1, allow_fallback=1)
        r.set_net(3, cls="wide", allow_fallback=True)
        self.assertEqual(r.net_settings(3), {"no_via": False, "via_cost": -1, "max_rips": -1, "cls": "wide",
                                             "allow_fallback": True})
        self.assertEqual(r.net_settings(4)["cls"], "thin")


# -- 3. the legacy table against tests/ref_router.py -------------------------------------------
def legacy_class_router(nx, ny, strict, pads, **kw):
    r = gridrouter.Router(nx, ny, 0.1, strict=strict, classes=LEGACY, rules=LEGACY_RULES,
                          merge_levels=True, edge_safe=False, **kw)
    for p in pads:      # a wide net (power 3) and the plane net: wide, falling back to thin
        if p[6] == 3 or p[0] == "GND":
            r.set_net(p[1], cls="wide", allow_fallback=True)
        else:
            r.set_net(p[1], cls="thin")
    return r


def geo_bookkeeping(r):
    """bookkeeping() without the widths (class mode logs class names, not wide flags)."""
    return bookkeeping(r)[:3]


class LegacyTable(unittest.TestCase):
    def test_end_to_end_vs_ref_router(self):
        boards = steps = rips = 0
        for k in range(max(3, int(16 * SCALE))):
            strict = k % 2 == 1
            rng = rng_for(92000 + k)
            nx, ny = rng.randint(70, 130), rng.randint(50, 90)
            pads, blocks = make_board(92000 + k, strict, nx, ny, rng.randint(6, 14))
            ref.configure(nx, ny, strict=strict, max_rips=25)
            pr = ref.Router()
            cr = legacy_class_router(nx, ny, strict, pads, max_rips=25)
            cr.on_warning = lambda *a: None
            out = []
            for r in (pr, cr):
                tr = []

                def rec(step, name, ripped, r=r, tr=tr):
                    tr.append((step, name, list(ripped), grids(r), geo_bookkeeping(r),
                               list(r.log), list(r.failed), r.rips,
                               sorted(x[:5] + x[6:] for x in r.routes()[0]),
                               sorted(r.routes()[1])))
                route_board(r, nx, pads, blocks, rec)
                out.append(tr)
            self.assertEqual(len(out[0]), len(out[1]))
            for a, b in zip(*out):
                d = first_diff(a[3], b[3], nx)
                self.assertIsNone(d, "board %d step %d: %s" % (k, a[0], d))
                self.assertEqual(a[:3], b[:3], "board %d step %d" % (k, a[0]))
                self.assertEqual(a[4:], b[4:], "board %d step %d: bookkeeping" % (k, a[0]))
            # the class widths: a wide net's track is 0.5 mm unless it fell back
            for net, d in cr._ew.items():
                self.assertTrue(set(d.values()) <= {0.2, 0.5})
            boards += 1
            steps += len(out[1])
            rips += cr.rips
        STATS["legacy"] = (boards, steps, rips)
        self.assertGreater(rips, 0)


# -- 4. random class tables against ref_router_ml ------------------------------------------------
TRACKS = (0.15, 0.2, 0.25, 0.3, 0.4, 0.5)
CLEARS = (0.1, 0.127, 0.15, 0.2)
VIAS = ((0.45, 0.2), (0.6, 0.3), (0.8, 0.4))


def random_classes(rng, edge_safe=None):
    """(classes, rules, edge_safe, merge_levels) with at most 8 levels."""
    while True:
        n = rng.randint(2, 4)
        names = ["Default"] + ["C%d" % k for k in range(1, n)]
        if rng.random() < 0.3:
            names[0] = "First"
        classes = {}
        for nm in names:
            dia, drill = rng.choice(VIAS)
            classes[nm] = {"track": rng.choice(TRACKS), "clearance": rng.choice(CLEARS),
                           "via_dia": dia, "drill": drill}
        for nm in names:
            if rng.random() < 0.5:
                classes[nm]["fallback"] = rng.choice([x for x in names if x != nm])
        rules = {"hole_clearance": rng.choice([0.2, 0.25]),
                 "hole_to_hole": rng.choice([0.25, 0.5]),
                 "via_pad_dist": rng.choice([0.0, 0.0, 0.1]),
                 "edge_clearance": rng.choice([0.2, 0.3])}
        if rng.random() < 0.3:
            rules["pad_clearance"] = 0.2
        es = rng.random() < 0.5 if edge_safe is None else edge_safe
        merge = rng.random() < 0.3
        try:
            gridrouter.class_table(classes, rules, 0.1, edge_safe=es, merge_levels=merge)
        except ValueError:
            continue
        return classes, rules, es, merge


def assign(rng, pads, classes):
    """{net: (class, allow_fallback)} for every net of pads."""
    names = list(classes)
    out = {}
    for p in pads:
        if p[1] not in out:
            out[p[1]] = (rng.choice(names), rng.random() < 0.5)
    return out


def planes_of(r):
    return [list(p) for p in (r.planes if hasattr(r, "planes") else r.novia_planes)]


def all_grids(r):
    g = r.grid if hasattr(r, "grid") else r._grid
    return [list(x) for lev in g for x in lev] + planes_of(r)


def grid_diff(a, b, nx):
    for g, (x, y) in enumerate(zip(a, b)):
        if x != y:
            k = next(k for k in range(len(x)) if x[k] != y[k])
            return "grid %d cell (%d,%d): %r != %r" % (g, k % nx, k // nx, x[k], y[k])
    return None


class VsOracle(unittest.TestCase):
    def run_boards(self, nl, n_boards, seed0):
        st = STATS.setdefault(nl, dict(boards=0, nets=0, rips=0, failed=0, fallbacks=0,
                                       levels=0, planes=0))
        for k in range(n_boards):
            rng = rng_for(seed0 + k)
            strict = rng.random() < 0.3
            nx, ny = rng.randint(60, 95), rng.randint(45, 70)
            classes, rules, es, merge = random_classes(rng)
            kw = {}
            if nl != 2:
                layers, cost = random_layers(rng, nl)
                kw = dict(layers=layers, layer_cost=cost)
            c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, classes=classes,
                                  rules=rules, edge_safe=es, merge_levels=merge, **kw)
            c.on_warning = lambda *a: None
            ref_ml.configure(nx, ny, strict=strict, max_rips=25, nl=nl, step=c.STEP,
                             layer_cost=c.layer_cost, mode=c.layer_modes, classes=c._ct)
            p = ref_ml.Router()
            routable = [l for l in range(nl) if c.layer_modes[l] != "none"]
            pads, blocks = make_board_ml(seed0 + k, strict, nx, ny, rng.randint(4, 8), nl,
                                         routable)
            cls_of = assign(rng, pads, classes)
            where = "nl=%d board %d" % (nl, k)
            states = []
            for r in (p, c):
                for net, (kk, fb) in sorted(cls_of.items()):
                    r.set_net(net, cls=kk, allow_fallback=fb)
                trace = []

                def chk(step, name, ripped, r=r, trace=trace):
                    trace.append((step, name, list(ripped), all_grids(r), bookkeeping_ml(r),
                                  {n: list(v) for n, v in r.log.items()}, list(r.failed),
                                  r.rips, list(r.fallbacks), dict(r.width)))
                route_board(r, nx, pads, blocks, chk)
                names = sorted(r.log)
                r.rebuild(names[:2] + ["no such net"])
                trace.append(("rebuild", all_grids(r), bookkeeping_ml(r), sorted(r.log),
                              list(r.failed), r.rips))
                states.append(trace)
            self.assertEqual(len(states[0]), len(states[1]), where)
            for a, b in zip(states[0], states[1]):
                if a != b:
                    d = grid_diff(a[3], b[3], nx) if a[0] != "rebuild" else \
                        grid_diff(a[1], b[1], nx)
                    diffs = [i for i in range(len(a)) if a[i] != b[i]]
                    self.fail("%s step %r: %s (fields %s)" % (where, a[0], d, diffs))
            st["boards"] += 1
            st["nets"] += len(states[0]) - 1
            st["rips"] += c.rips
            st["failed"] += len(c.failed)
            st["fallbacks"] += len(c.fallbacks)
            st["levels"] += c._ct.nlev
            st["planes"] += c._ct.nplanes

    def test_2_layers(self):
        self.run_boards(2, max(3, int(16 * SCALE)), 93000)

    def test_4_layers(self):
        self.run_boards(4, max(2, int(10 * SCALE)), 94000)


# -- 5. exact geometric clearance check -----------------------------------------------------------
def pt_seg(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    L = vx * vx + vy * vy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L))
    return math.hypot(ax + t * vx - px, ay + t * vy - py)


def _cross(ax, ay, bx, by, cx, cy):
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def seg_seg(a, b):
    ax, ay, bx, by = a
    cx, cy, dx, dy = b
    d1, d2 = _cross(cx, cy, dx, dy, ax, ay), _cross(cx, cy, dx, dy, bx, by)
    d3, d4 = _cross(ax, ay, bx, by, cx, cy), _cross(ax, ay, bx, by, dx, dy)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 and d2 and d3 and d4:
        return 0.0
    return min(pt_seg(ax, ay, cx, cy, dx, dy), pt_seg(bx, by, cx, cy, dx, dy),
               pt_seg(cx, cy, ax, ay, bx, by), pt_seg(dx, dy, ax, ay, bx, by))


def pt_rect(px, py, r):
    x0, y0, x1, y1 = r
    return math.hypot(max(x0 - px, 0.0, px - x1), max(y0 - py, 0.0, py - y1))


def seg_rect(s, r):
    ax, ay, bx, by = s
    x0, y0, x1, y1 = r
    if x0 <= ax <= x1 and y0 <= ay <= y1 or x0 <= bx <= x1 and y0 <= by <= y1:
        return 0.0
    edges = ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0))
    return min(seg_seg(s, e) for e in edges)


TOL = 1e-6


def clearance_errors(r, pads, cls_of, rules, nx, ny):
    """Every pair of copper objects of different nets closer than the rules allow."""
    ct = r._ct
    ru = ct.rules
    G = r.G
    segs, vias = r.routes(sizes=True)

    def cands(net):
        k, fb = cls_of.get(net, (ct.default, False))
        return [ct.cls[k]] + ([ct.cls[ct.cls[k]["fallback"]]] if fb and ct.cls[k]["fallback"]
                              else [])

    def seg_c(net, w):
        return min(c["clearance"] for c in cands(net) if c["track"] == w)

    def via_c(net, dia, drill):
        return min(c["clearance"] for c in cands(net) if (c["via_dia"], c["drill"]) == (dia, drill))
    # pad stubs lie inside their pad (from its centre to the path's end cell): checked as the pad
    stubs = {(net,) + tuple(st) for net, sts in r.stubs.items() for st in sts}
    S = [(s[0], s[1:5], s[5] / 2, seg_c(s[6], s[5]), s[6]) for s in segs
         if (s[6],) + s[:5] not in stubs]
    V = [(v[0], v[1], v[3], v[4], via_c(v[2], v[3], v[4]), v[2]) for v in vias]
    P = []
    for name, net, layers, cx, cy, box, power in pads:
        k = cls_of.get(net, (ct.default, False))[0]
        P.append((set(layers), box, max(ct.cls[k]["clearance"], ru["pad_clearance"] or 0.0), net))
    errs = []
    xmax, ymax = (nx - 1) * G, (ny - 1) * G
    for i, (la, a, ha, ca, na) in enumerate(S):
        e = ru["edge_clearance"] + ha
        if min(a[0], a[2], a[1], a[3]) < e - TOL or max(a[0], a[2]) > xmax - e + TOL or \
                max(a[1], a[3]) > ymax - e + TOL:
            errs.append(("seg-edge", a))
        for lb, b, hb, cb, nb in S[i + 1:]:
            if na != nb and la == lb and seg_seg(a, b) < ha + hb + max(ca, cb) - TOL:
                errs.append(("seg-seg", na, a, nb, b))
        for x, y, dia, drill, cv, nv in V:
            if nv == na:
                continue
            d = pt_seg(x, y, *a)
            if d < ha + dia / 2 + max(ca, cv) - TOL or d < ha + drill / 2 + ru["hole_clearance"] - TOL:
                errs.append(("seg-via", na, a, nv, (x, y)))
        for layers, box, cp, npd in P:
            if npd != na and la in layers and seg_rect(a, box) < ha + max(ca, cp) - TOL:
                errs.append(("seg-pad", na, a, npd, box))
    for i, (x, y, dia, drill, cv, nv) in enumerate(V):
        e = ru["edge_clearance"] + dia / 2
        if min(x, y) < e - TOL or x > xmax - e + TOL or y > ymax - e + TOL:
            errs.append(("via-edge", (x, y)))
        for x2, y2, dia2, drill2, cv2, nv2 in V[i + 1:]:
            d = math.hypot(x - x2, y - y2)
            if d < drill / 2 + drill2 / 2 + ru["hole_to_hole"] - TOL:
                errs.append(("hole-hole", nv, (x, y), nv2, (x2, y2)))
            if nv != nv2 and (d < dia / 2 + dia2 / 2 + max(cv, cv2) - TOL or
                              d < drill / 2 + ru["hole_clearance"] + dia2 / 2 - TOL or
                              d < drill2 / 2 + ru["hole_clearance"] + dia / 2 - TOL):
                errs.append(("via-via", nv, (x, y), nv2, (x2, y2)))
        for layers, box, cp, npd in P:
            d = pt_rect(x, y, box)
            if d < dia / 2 - TOL:           # the no-via zone of every pad, for every net
                errs.append(("via-in-pad", nv, (x, y), npd, box))
            if npd != nv and (d < dia / 2 + max(cv, cp) - TOL or
                              d < dia / 2 + ru["via_pad_dist"] - TOL or
                              d < drill / 2 + ru["hole_clearance"] - TOL):
                errs.append(("via-pad", nv, (x, y), npd, box))
    return errs


class Geometry(unittest.TestCase):
    def test_random_boards(self):
        boards = segs = vias = 0
        for k in range(max(3, int(16 * SCALE))):
            rng = rng_for(95000 + k)
            strict = rng.random() < 0.3
            nx, ny = rng.randint(70, 110), rng.randint(50, 80)
            nl = rng.choice([2, 2, 4])
            classes, rules, es, merge = random_classes(rng, edge_safe=True)
            kw = {} if nl == 2 else dict(layers=[{}] * nl)
            r = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=40, classes=classes,
                                  rules=rules, merge_levels=merge, **kw)
            r.on_warning = lambda *a: None
            pads, blocks = make_board_ml(95000 + k, strict, nx, ny, rng.randint(5, 10), nl,
                                         list(range(nl)))
            cls_of = assign(rng, pads, classes)
            for net, (kk, fb) in cls_of.items():
                r.set_net(net, cls=kk, allow_fallback=fb)
            route_board(r, nx, pads, blocks)
            errs = clearance_errors(r, pads, cls_of, rules, nx, ny)
            self.assertEqual(errs, [], "board %d: %d errors, first %r" % (k, len(errs), errs[:3]))
            s, v = r.routes()
            segs += len(s)
            vias += len(v)
            boards += 1
        STATS["geometry"] = (boards, segs, vias)
        self.assertGreater(vias, 0)


# -- 6. fallback ----------------------------------------------------------------------------------
def channel_router(gap=True):
    """A 120 x 60 board split by two pads of net 9 on both layers with a 0.8 mm gap between
    them: a 0.2 mm track (0.15 mm clearance) fits through it, a 0.5 mm one does not."""
    r = gridrouter.Router(120, 60, 0.1, classes=LEGACY, rules=LEGACY_RULES)
    r.on_warning = lambda *a: None
    r.add_pad(9, (0, 1), 6.0, 1.3, 5.8, 0.0, 6.2, 2.6, 0)
    r.add_pad(9, (0, 1), 6.0, 4.7, 5.8, 3.4 if gap else 2.6, 6.2, 6.0, 0)
    return r


class Fallback(unittest.TestCase):
    def pads(self, r, net):
        out = []
        for k, (cx, cy) in enumerate(((2.0, 3.0), (10.0, 3.0))):
            box = (cx - 0.3, cy - 0.3, cx + 0.3, cy + 0.3)
            r.add_pad(net, (0,), cx, cy, *box, 0)
            out.append([cx, cy, (0,), box, "P%d" % k])
        for p in out:
            from common import pad_cells
            p[3] = pad_cells(r, net, p[2], p[3], r.NX)
        return out

    def test_no_fallback(self):
        r = channel_router()
        r.set_net(1, cls="wide")
        pads = self.pads(r, 1)
        r.snapshot()
        r.route_net(1, "N", pads, False, 0)
        self.assertEqual(r.failed, [("N", "P1")])
        reason, detail = r.failures[("N", "P1")]
        self.assertEqual(reason, "no_path")
        self.assertIn("no path at class wide width 0.5 mm", detail)
        self.assertNotIn("fallback", detail)
        self.assertEqual(r.fallbacks, [])

    def test_fallback(self):
        r = channel_router()
        r.set_net(1, cls="wide", allow_fallback=True)
        pads = self.pads(r, 1)
        r.snapshot()
        r.route_net(1, "N", pads, False, 0)
        self.assertEqual(r.failed, [])
        self.assertEqual(r.fallbacks, [("N", "P1", "wide", "thin")])
        self.assertEqual({s[5] for s in r.routes()[0]}, {0.2})
        self.assertEqual(r.log["N"][0][2], "thin")

    def test_fallback_fails_too(self):
        r = channel_router(gap=False)
        r.set_net(1, cls="wide", allow_fallback=True)
        pads = self.pads(r, 1)
        r.snapshot()
        r.route_net(1, "N", pads, False, 0)
        reason, detail = r.failures[("N", "P1")]
        self.assertEqual(reason, "no_path")
        self.assertIn("class wide width 0.5 mm or at the fallback class thin width 0.2 mm",
                      detail)


# -- 7. drop_to_plane and pad zones --------------------------------------------------------------
class PadZones(unittest.TestCase):
    def test_drop_to_plane_never_in_a_pad(self):
        n = vias = 0
        for k in range(max(4, int(20 * SCALE))):
            rng = rng_for(96000 + k)
            nx, ny = 80, 60
            classes, rules, es, merge = random_classes(rng)
            r = gridrouter.Router(nx, ny, 0.1, classes=classes, rules=rules, edge_safe=es,
                                  merge_levels=merge)
            r.on_warning = lambda *a: None
            pads, blocks = make_board(96000 + k, False, nx, ny, 6)
            cls_of = assign(rng, pads, classes)
            for net, (kk, fb) in cls_of.items():
                r.set_net(net, cls=kk, allow_fallback=fb)
            setup_board(r, nx, pads, blocks)
            for x, y, net, dia, drill in r.routes(sizes=True)[1]:
                plane = r._ct.planes.index((dia, drill))
                for p in pads:
                    self.assertGreaterEqual(pt_rect(x, y, p[5]), r._ct.zone[plane] - TOL)
                vias += 1
            n += 1
        STATS["zones"] = (n, vias)
        self.assertGreater(vias, 0)

    def test_allow_vias(self):
        for classes in (None, LEGACY):
            kw = {} if classes is None else {"classes": classes}
            r = gridrouter.Router(40, 30, **kw)
            r.add_pad(1, (0,), 1.5, 1.5, 1.2, 1.2, 1.8, 1.8, 0)
            r.add_pad(2, (0,), 2.5, 1.5, 2.2, 1.2, 2.8, 1.8, 0, allow_vias=True)
            idx1, idx2 = 15 * 40 + 15, 15 * 40 + 25
            self.assertEqual((r.novia[idx1], r.novia[idx2]), (1, 0))
            self.assertTrue(r.via_ok(idx2, 2))
            self.assertFalse(r.via_ok(idx1, 1))


# -- 8. no-via planes after a rip; the 2-level calls ---------------------------------------------
TWO_VIAS = {"Default": {"track": 0.2, "clearance": 0.15, "via_dia": 0.45, "drill": 0.2},
            "Power": {"track": 0.5, "clearance": 0.2, "via_dia": 0.8, "drill": 0.4}}


class Planes(unittest.TestCase):
    def test_rip_restores_planes(self):
        r = gridrouter.Router(80, 60, classes=TWO_VIAS)
        self.assertEqual(len(r.novia_planes), 2)
        r.add_pad(1, (0,), 2.0, 2.0, 1.7, 1.7, 2.3, 2.3, 0)
        r.set_net(2, cls="Power")
        r.add_via(2, 30, 30, 0)
        r.snapshot()
        before = (all_grids(r), [list(p) for p in r.hard_novia_planes])
        r.set_net(3, cls="Default")
        r.commit(3, [(0, 40 * 80 + 10), (0, 40 * 80 + 11), (1, 40 * 80 + 11), (1, 40 * 80 + 12)],
                 False, 0)
        r.add_via(3, 50, 20, 0, cls="Power")
        after = all_grids(r)
        self.assertNotEqual(after, before[0])
        self.assertTrue(r.novia_planes[0][40 * 80 + 11] and r.novia_planes[1][40 * 80 + 11])
        vs = sorted(r.routes(sizes=True)[1])
        self.assertIn((5.0, 2.0, 3, 0.8, 0.4), vs)
        self.assertIn((1.1, 4.0, 3, 0.45, 0.2), vs)
        r.rip(3)
        self.assertEqual(all_grids(r), before[0])
        self.assertEqual([list(p) for p in r.hard_novia_planes], before[1])

    def test_two_level_calls(self):
        r = gridrouter.Router(60, 40, classes=TWO_VIAS)
        ct = r._ct
        tl = [k for k, lv in enumerate(ct.levels) if lv["track"]]
        vl = [k for k, lv in enumerate(ct.levels) if lv["via"]]
        r.claim_rect(5, (0,), 2.0, 2.0, 2.0, 2.0, 0.0, 0.3)
        for lev in range(ct.nlev):
            g = r._grid[lev][0]
            want = 5 if lev in tl else 0
            if lev in vl:
                want = 5
            self.assertEqual(g[20 * 60 + 20], want, lev)
            self.assertEqual(g[20 * 60 + 23], 5 if lev in vl else 0, lev)
        r.block_cells(1, 40, 30, 41, 31, levels=(1,))
        for lev in range(ct.nlev):
            self.assertEqual(r._grid[lev][1][30 * 60 + 40], gridrouter.BLOCK if lev in vl else 0)
        r.snapshot()
        r.claim_disc(7, 0, 10, 30, 1, 2)
        for lev in range(ct.nlev):
            self.assertEqual(r._grid[lev][0][30 * 60 + 12], 7 if lev in vl else 0)
        self.assertEqual(r.owners(1, [(0, 30 * 60 + 12)]), {7})
        self.assertEqual(r.owners(0, [(0, 30 * 60 + 12)]), {7} if set(tl) & set(vl) else set())
        self.assertFalse(r.path_free(1, [(0, 30 * 60 + 12)], 8))
        with self.assertRaises(ValueError):
            r.block_cells(0, 1, 1, 2, 2, levels=(2,))


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    if "radius" in STATS:
        print("R(s): %d cases equal to the formula, none smaller than the brute-force count"
              % STATS["radius"])
    if "legacy" in STATS:
        print("legacy table vs ref_router: %d boards, %d route_net calls, %d rip-ups, identical"
              % STATS["legacy"])
    for nl in (2, 4):
        if nl in STATS:
            s = STATS[nl]
            print("class mode vs ref_router_ml, %d layers: %d boards, %d nets routed, %d rips, "
                  "%d failed, %d fallbacks, %d levels, %d planes in all, identical"
                  % (nl, s["boards"], s["nets"], s["rips"], s["failed"], s["fallbacks"],
                     s["levels"], s["planes"]))
    if "geometry" in STATS:
        print("geometry: %d boards, %d segments, %d vias, no clearance violation" % STATS["geometry"])
    if "zones" in STATS:
        print("pad zones: %d boards, %d plane vias, none in a pad zone" % STATS["zones"])
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
