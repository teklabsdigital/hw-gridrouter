# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""The general search rt_search_ml against the generalised oracle tests/ref_router_ml.py.

1. N layers: random boards with 2, 3, 4, 6 and 8 layers and 2 to 4 levels.  Each board has
   its own per-layer step rows (preferred direction, wrong-way and diagonal factors), layer
   modes (route, links, none), a layer-cost matrix (uniform, symmetric or asymmetric), a
   per-claimer radius table per level, edge frames and pad clearances per level.  The scene
   (keep-outs, pads, commits with vias, direct writes, snapshot, logged commits) is built
   in both; then random searches with every rt_query field: level, via_level, goal,
   max_cost, max_expand, via_goal, relax, no_via, via_cost, layer_mask and bans.  A
   query's via_cost replaces the board's base via cost (via_base) and keeps each pair's
   extra over it, clamped at 0 (some boards have a base above their cheapest pair).  Found
   paths are committed and nets ripped between searches (relax then crosses rippable
   claims made after the snapshot).  Compared: path, cost, new_via, expanded states and
   status of every search; every grid, via_ok and owners after the scene and after every
   commit and rip.
2. Two layers: rt_search_ml with the legacy settings against rt_search on the same router
   (path, cost, new_via, expanded, status, heap statistics), and a router from rt_new_ml
   (2 layers, 2 levels) against one from rt_new.
3. Argument checks of rt_new_ml and rt_search_ml.

Run: python3 tests/test_search_ml.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import ctypes
import unittest

from common import (SCALE, apply, first_diff_ml, grids, grids_ml, gridrouter, make_c,
                    random_ops, ref, rng_for)
import ref_router_ml as ref_ml
from test_search import random_search

STATS = {}
BLOCK = gridrouter.BLOCK
G = 0.1


# -- configuration and scene --------------------------------------------------------------
def random_config(rng, nl, nlev, strict):
    dirs = gridrouter.make_dirs(strict)
    step = []
    for _ in range(nl):
        rows = gridrouter.make_step(dirs, rng.choice([1.0, 1.6, 2.0, 3.0]),
                                    rng.choice([1.0, 1.2, 1.5]))
        step.append(rows[rng.randrange(2)])            # preferred x or y
    kind = rng.random()
    if kind < 0.3:
        c = rng.choice([40, 250, 400])
        layer_cost = [[c] * nl for _ in range(nl)]
    elif kind < 0.6:                                    # symmetric, by layer distance or random
        layer_cost = [[0] * nl for _ in range(nl)]
        for a in range(nl):
            for b in range(a + 1, nl):
                c = 60 * (b - a) + 40 if rng.random() < 0.5 else rng.randint(20, 600)
                layer_cost[a][b] = layer_cost[b][a] = c
    else:                                               # asymmetric
        layer_cost = [[0 if a == b else rng.randint(10, 700) for b in range(nl)]
                      for a in range(nl)]
    mode = [rng.choice(["route"] * 6 + ["links", "none"]) for _ in range(nl)]
    if all(m == "none" for m in mode):
        mode[rng.randrange(nl)] = "route"
    radii = {}
    for k, base in (("thin", 1), ("wide", 2), ("via", 2)):
        r = [base + rng.randint(0, 2)]
        for _ in range(nlev - 1):
            r.append(r[-1] + rng.randint(0, 2))
        radii[k] = tuple(r)
    edge = tuple(round(rng.uniform(0.0, 0.5), 2) for _ in range(nlev))
    pad_clear = tuple(round(rng.uniform(0.1, 0.45), 2) for _ in range(nlev))
    return dict(nl=nl, nlev=nlev, strict=strict, step=step, layer_cost=layer_cost, mode=mode,
                radii=radii, via_space=rng.randint(3, 8), edge=edge, pad_clear=pad_clear,
                rip_cost=rng.choice([80, 150, 300]), via_base=rng.choice([0, 40, 250, 400, 650]))


def make_ml_pair(nx, ny, cfg):
    ref_ml.configure(nx, ny, strict=cfg["strict"], rip_cost=cfg["rip_cost"], nl=cfg["nl"],
                     nlev=cfg["nlev"], step=cfg["step"], layer_cost=cfg["layer_cost"],
                     mode=cfg["mode"], radii=cfg["radii"], via_space=cfg["via_space"],
                     edge=cfg["edge"], pad_clear=cfg["pad_clear"], via_cost=cfg["via_base"])
    cr = gridrouter.Router._new_ml(nx, ny, cfg["nl"], cfg["nlev"], strict=cfg["strict"],
                                   step=cfg["step"], layer_cost=cfg["layer_cost"],
                                   mode=cfg["mode"], rip_cost=cfg["rip_cost"],
                                   edge_margin=cfg["edge"], via_base=cfg["via_base"])
    return ref_ml.Router(), CScene(cr, cfg)


class CScene:
    """The C side of a scene: an N-layer router claimed through the private _ml helpers
    exactly the way ref_router_ml's methods claim (grids only, no bookkeeping)."""

    def __init__(self, r, cfg):
        self.r, self.cfg = r, cfg
        self.vias, self.snap_vias = {}, None

    def claim_rect(self, net, layers, x0, y0, x1, y1, ds):
        r = self.r
        for level, d in enumerate(ds):              # the reference's index formulas
            i0 = max(0, int((x0 - d) / G - 1e-6) + (1 if x0 - d > 0 else 0))
            j0 = max(0, int((y0 - d) / G - 1e-6) + (1 if y0 - d > 0 else 0))
            i1 = min(r.NX - 1, int((x1 + d) / G + 1e-6))
            j1 = min(r.NY - 1, int((y1 + d) / G + 1e-6))
            for layer in layers:
                gridrouter._check(r._L.rt_claim_rect(r._r, net, level, layer, i0, j0, i1, j1))

    def novia_rect(self, i0, j0, i1, j1):
        gridrouter._check(self.r._L.rt_novia_rect(self.r._r, i0, j0, i1, j1))

    def block_rect(self, x0, y0, x1, y1):
        r = self.r
        self.claim_rect(BLOCK, range(r._nl), x0, y0, x1, y1, [0.0] * r._nlev)
        self.novia_rect(max(0, int(x0 / G)), max(0, int(y0 / G)), min(r.NX - 1, int(x1 / G) + 1),
                        min(r.NY - 1, int(y1 / G) + 1))

    def add_pad(self, net, layers, cx, cy, x0, y0, x1, y1, power):
        r = self.r
        self.claim_rect(net, layers, x0, y0, x1, y1, [c + 0.1 * power for c in self.cfg["pad_clear"]])
        d = ref_ml.VIA_DIA / 2 + 0.1
        self.novia_rect(max(0, int((x0 - d) / G)), max(0, int((y0 - d) / G)),
                        min(r.NX - 1, int((x1 + d) / G) + 1), min(r.NY - 1, int((y1 + d) / G) + 1))

    def commit(self, net, path, wide, power, end_via=False):
        rad = [x + int(power) for x in self.cfg["radii"]["wide" if wide else "thin"]]
        self.r._claim_path_ml(net, path, rad)
        nx = self.r.NX
        for k in range(1, len(path)):
            if path[k][0] != path[k - 1][0]:
                idx = path[k][1]
                self.add_via(net, idx % nx, idx // nx, power)
        if end_via:
            idx = path[-1][1]
            self.add_via(net, idx % nx, idx // nx, power)

    def add_via(self, net, i, j, power):
        vs = self.vias.setdefault(net, set())
        if (i, j) in vs:
            return
        vs.add((i, j))
        rad = [x + int(power) for x in self.cfg["radii"]["via"]]
        self.r._add_via_ml(net, i, j, rad, self.cfg["via_space"])

    def snapshot(self):
        gridrouter._check(self.r._L.rt_snapshot(self.r._r))
        self.snap_vias = {n: set(v) for n, v in self.vias.items()}

    def rip(self, net):
        gridrouter._check(self.r._L.rt_rip(self.r._r, net))
        self.vias[net] = set(self.snap_vias.get(net, ()))


def random_path_ml(rng, nx, ny, dirs, n, nl):
    """A random walk of n cells that sometimes changes to any other layer."""
    layer = rng.randrange(nl)
    i, j = rng.randrange(nx), rng.randrange(ny)
    path = [(layer, j * nx + i)]
    d = rng.randrange(len(dirs))
    while len(path) < n:
        x = rng.random()
        if x < 0.08 and path[-1][0] == layer and len(path) > 1:
            layer = rng.choice([l for l in range(nl) if l != layer])
            path.append((layer, j * nx + i))
            continue
        if x < 0.3:
            d = rng.randrange(len(dirs))
        a, b = i + dirs[d][0], j + dirs[d][1]
        if not (0 <= a < nx and 0 <= b < ny):
            d = rng.randrange(len(dirs))
            continue
        i, j = a, b
        path.append((layer, j * nx + i))
    return path


def random_scene(rng, nx, ny, dirs, n_nets, nl):
    """(name, args) operations; the commits after the snapshot are logged (no end_via, so that
    the oracle's replay is complete)."""
    W, H = (nx - 1) * G, (ny - 1) * G
    ops = []
    for _ in range(rng.randint(0, 2)):
        x0, y0 = rng.uniform(-0.5, W), rng.uniform(-0.5, H)
        ops.append(("block_rect", (x0, y0, x0 + rng.uniform(0.2, 2.0), y0 + rng.uniform(0.2, 2.0))))
    for _ in range(rng.randint(4, 4 + int(nx * ny / 300))):
        net = rng.randint(1, n_nets)
        if rng.random() < 0.3:
            layers = tuple(range(nl))
        else:
            layers = tuple(sorted(rng.sample(range(nl), rng.randint(1, min(2, nl)))))
        hw, hh = rng.uniform(0.1, 0.8), rng.uniform(0.1, 0.8)
        cx, cy = rng.uniform(hw + 0.05, W - hw - 0.05), rng.uniform(hh + 0.05, H - hh - 0.05)
        ops.append(("add_pad", (net, layers, cx, cy, cx - hw, cy - hh, cx + hw, cy + hh,
                                rng.choice([0, 0, 0, 1, 3]))))
    for _ in range(rng.randint(0, 3)):
        ops.append(("commit", (rng.randint(1, n_nets),
                               random_path_ml(rng, nx, ny, dirs, rng.randint(2, 40), nl),
                               rng.random() < 0.3, rng.choice([0, 0, 1]), rng.random() < 0.3)))
    if rng.random() < 0.5:
        ops.append(("add_via", (rng.randint(1, n_nets), rng.randrange(nx), rng.randrange(ny),
                                rng.choice([0, 1]))))
    if rng.random() < 0.4:
        i0, j0 = rng.randrange(nx), rng.randrange(ny)
        ops.append(("setblock", (rng.randrange(nl), i0, j0, min(nx - 1, i0 + rng.randint(0, 15)),
                                 min(ny - 1, j0 + rng.randint(0, 15)))))
    ops.append(("snapshot", ()))
    for _ in range(rng.randint(0, 6)):
        ops.append(("logged", (rng.randint(1, n_nets),
                               random_path_ml(rng, nx, ny, dirs, rng.randint(2, 60), nl),
                               rng.random() < 0.3, rng.choice([0, 0, 1]))))
    return ops


def apply_ml(pm, cs, ops):
    nx = cs.r.NX
    for name, args in ops:
        if name == "setblock":              # a direct write on every level, like BUCK_AREA
            layer, i0, j0, i1, j1 = args
            for j in range(j0, j1 + 1):
                for i in range(i0, i1 + 1):
                    for lev in range(cs.r._nlev):
                        pm.grid[lev][layer][j * nx + i] = BLOCK
                        cs.r._grid[lev][layer][j * nx + i] = BLOCK
        elif name == "logged":
            commit_both(pm, cs, *args)
        elif name == "add_pad":
            pm.add_pad(*args)
            cs.add_pad(*args)
        else:
            getattr(pm, name)(*args)
            getattr(cs, name)(*args)


def commit_both(pm, cs, net, path, wide, power):
    pm.log.setdefault("N%d" % net, []).append((net, path, wide, power))
    pm.commit(net, path, wide, power)
    cs.commit(net, path, wide, power)


def rip_both(pm, cs, net):
    pm.rebuild(["N%d" % net])
    cs.rip(net)


def random_query(rng, nx, ny, n_nets, pm, nl, nlev, snapped):
    nc = nx * ny
    net = rng.randint(1, n_nets + 1)
    level = rng.randrange(nlev)

    def cells(k):
        out = set()
        for _ in range(k):
            for _ in range(30):
                c = (rng.randrange(nl), rng.randrange(nc))
                if pm.grid[level][c[0]][c[1]] in (0, net) or rng.random() < 0.1:
                    break
            out.add(c)
        return out
    own = sorted(pm.padcell.get(net, {}))
    if own and rng.random() < 0.5:
        src = set(rng.sample(own, min(len(own), rng.randint(1, 20))))
    else:
        src = cells(rng.randint(1, 4))
    if own and rng.random() < 0.4:
        tgt = set(rng.sample(own, min(len(own), rng.randint(1, 20))))
    else:
        tgt = cells(rng.randint(1, 12))
    other = [l for l in range(nl) if l not in {c[0] for c in src}]
    if other and rng.random() < 0.35:              # a path must change layer
        layer = rng.choice(other)
        tgt = {(layer, idx) for _, idx in tgt}
    goal = None
    if rng.random() < 0.6:
        if rng.random() < 0.7:
            idx = sorted(tgt)[0][1]
            goal = (idx % nx, idx // nx)
        else:
            goal = (rng.randrange(nx), rng.randrange(ny))
    q = dict(level=level, goal=goal)
    if rng.random() < 0.7:
        q["via_level"] = 1
    else:
        q["via_level"] = rng.randrange(nlev)
    if rng.random() < 0.2:
        q["max_cost"] = rng.choice([0, 50, 300, 600, 1500, 600.5])
    if rng.random() < 0.25:
        q["max_expand"] = rng.choice([1, 2, 10, 100, 500, 3000])
    q["via_goal"] = rng.random() < 0.2
    q["relax"] = snapped and rng.random() < 0.35
    q["no_via"] = rng.random() < 0.1
    if rng.random() < 0.3:
        q["via_cost"] = rng.choice([0, 30, 250, 777])
    if rng.random() < 0.4:
        m = rng.randrange(1, 1 << nl)
        if rng.random() < 0.2:
            m |= 1 << rng.randrange(nl, 32)         # bits beyond the layers are ignored
        q["layer_mask"] = m
    ban = set()
    if rng.random() < 0.4:
        for _ in range(rng.randint(1, 4)):          # walls of banned cells
            layer, i, j = rng.randrange(nl), rng.randrange(nx), rng.randrange(ny)
            n = rng.randint(5, 40)
            if rng.random() < 0.5:
                ban.update((layer, j * nx + a) for a in range(i, min(nx, i + n)))
            else:
                ban.update((layer, b * nx + i) for b in range(j, min(ny, j + n)))
        if rng.random() < 0.3:
            ban.add(sorted(src)[0])
            ban.add(sorted(tgt)[-1])
    q["ban"] = sorted(ban)
    return net, src, tgt, q


def oracle_query(pm, net, src, tgt, q):
    return pm.search(net, src, tgt, False, goal=q["goal"], max_cost=q.get("max_cost"),
                     via_goal=q["via_goal"], relax=q["relax"], level=q["level"],
                     via_level=q["via_level"], max_expand=q.get("max_expand", 0),
                     no_via=q["no_via"], via_cost=q.get("via_cost"),
                     layer_mask=q.get("layer_mask"), ban=q["ban"])


def c_query(cr, net, src, tgt, q):
    return cr._search_ml(net, src, tgt, level=q["level"], via_level=q["via_level"],
                         goal=q["goal"], max_cost=q.get("max_cost"),
                         max_expand=q.get("max_expand", 0), via_goal=q["via_goal"],
                         relax=q["relax"], no_via=q["no_via"], via_cost=q.get("via_cost"),
                         layer_mask=q.get("layer_mask"), ban=q["ban"])


# -- 1. N layers -----------------------------------------------------------------------------
class SearchMlVsOracle(unittest.TestCase):
    def compare_state(self, pm, cs, where, rng):
        r = cs.r
        nx, nl, nlev = r.NX, r._nl, r._nlev
        d = first_diff_ml(grids_ml(pm), grids_ml(r), nx, nl)
        self.assertIsNone(d, "%s: %s" % (where, d))
        nc = r.NC
        for k in range(rng.randrange(5), nc, 11):
            for net in (1, 2):
                lev = k % nlev
                self.assertEqual(pm.via_ok(k, net, lev), r._via_ok_ml(k, net, lev), where)
        if pm.own is not None:
            for _ in range(20):
                lev = rng.randrange(nlev)
                cells = [(rng.randrange(nl), rng.randrange(nc)) for _ in range(rng.randint(1, 30))]
                want = set()
                for layer, idx in cells:
                    want |= pm.own.get((lev, layer, idx), set())
                self.assertEqual(r.owners(lev, cells), want, where)

    def run_layers(self, nl, n_scenes, n_search, seed0):
        st = STATS.setdefault(nl, dict(scenes=0, searches=0, found=0, status={}, vias=0,
                                       far_vias=0, banned=0, commits=0, rips=0, via_cost=0,
                                       clamped=0))
        for sc in range(n_scenes):
            rng = rng_for(seed0 + sc)
            strict = rng.random() < 0.3
            nlev = rng.randint(2, 4)
            cfg = random_config(rng, nl, nlev, strict)
            nx, ny = rng.randint(25, 70), rng.randint(20, 50)
            pm, cs = make_ml_pair(nx, ny, cfg)
            cr = cs.r
            n_nets = rng.randint(2, 7)
            dirs = gridrouter.make_dirs(strict)
            apply_ml(pm, cs, random_scene(rng, nx, ny, dirs, n_nets, nl))
            where = "nl=%d scene %d (nlev %d, strict %s)" % (nl, sc, nlev, strict)
            self.compare_state(pm, cs, where, rng)
            for qn in range(n_search):
                net, src, tgt, q = random_query(rng, nx, ny, n_nets, pm, nl, nlev, True)
                a = oracle_query(pm, net, src, tgt, q)
                b = c_query(cr, net, src, tgt, q)
                w = "%s search %d %r" % (where, qn, q)
                self.assertEqual((a, pm.last_cost, pm.last_expanded, pm.last_status),
                                 (b, cr.last_cost, cr.last_expanded, cr.last_status), w)
                st["searches"] += 1
                st["status"][pm.last_status] = st["status"].get(pm.last_status, 0) + 1
                if q.get("via_cost") is not None:
                    st["via_cost"] += 1
                    lc = cfg["layer_cost"]
                    st["clamped"] += any(q["via_cost"] + lc[a][b] - cfg["via_base"] < 0
                                         for a in range(nl) for b in range(nl) if a != b)
                st["banned"] += bool(q["ban"])
                path = a[0]
                if path is not None:
                    st["found"] += 1
                    ch = [(path[k - 1][0], path[k][0]) for k in range(1, len(path))
                          if path[k - 1][0] != path[k][0]]
                    st["vias"] += bool(ch)
                    st["far_vias"] += any(abs(x - y) > 1 for x, y in ch)
                    if rng.random() < 0.35:
                        commit_both(pm, cs, net, path, rng.random() < 0.3, rng.choice([0, 1]))
                        st["commits"] += 1
                        self.compare_state(pm, cs, w + " after commit", rng)
                if rng.random() < 0.12:
                    victim = rng.randint(1, n_nets + 1)
                    rip_both(pm, cs, victim)
                    st["rips"] += 1
                    self.compare_state(pm, cs, w + " after rip of %d" % victim, rng)
            self.compare_state(pm, cs, where + " at the end", rng)
            st["scenes"] += 1

    def test_2_layers(self):
        self.run_layers(2, max(4, int(60 * SCALE)), 20, 60000)

    def test_3_layers(self):
        self.run_layers(3, max(4, int(100 * SCALE)), 20, 61000)

    def test_4_layers(self):
        self.run_layers(4, max(4, int(100 * SCALE)), 20, 62000)

    def test_6_layers(self):
        self.run_layers(6, max(3, int(60 * SCALE)), 20, 63000)

    def test_8_layers(self):
        self.run_layers(8, max(3, int(60 * SCALE)), 20, 64000)

    def test_zz_coverage(self):
        """Every status and vias across more than one layer occurred (runs after the others)."""
        if not all(nl in STATS for nl in (3, 4, 6, 8)):
            self.skipTest("only with all four layer tests")
        tot = {}
        for nl in (3, 4, 6, 8):
            for k, v in STATS[nl]["status"].items():
                tot[k] = tot.get(k, 0) + v
        self.assertEqual(sorted(tot), [0, 1, 2, 3], tot)
        self.assertGreater(sum(STATS[nl]["far_vias"] for nl in (3, 4, 6, 8)), 0)
        self.assertGreater(sum(STATS[nl]["clamped"] for nl in (3, 4, 6, 8)), 0)


class TraceMl(unittest.TestCase):
    """The -DRT_TRACE hook in rt_search_ml at 3 and 8 layers: the first expansion of every
    (layer, cell), in pop order, with its cost, equals the oracle's (test_trace.HeapSpy)."""

    def test_trace_vs_oracle(self):
        from gridrouter import recorder
        from test_trace import HeapSpy
        new_traced = recorder._rebind(gridrouter.Router._new_ml.__func__,
                                      dict(vars(gridrouter), _load=recorder.load_traced))
        n = entries = 0
        for sc in range(max(2, int(12 * SCALE))):
            rng = rng_for(67000 + sc)
            nl = (3, 8)[sc % 2]
            nlev = rng.randint(2, 3)
            cfg = random_config(rng, nl, nlev, rng.random() < 0.3)
            nx, ny = rng.randint(25, 60), rng.randint(20, 45)
            pm, cs = make_ml_pair(nx, ny, cfg)
            cr = new_traced(gridrouter.Router, nx, ny, nl, nlev, strict=cfg["strict"],
                            step=cfg["step"], layer_cost=cfg["layer_cost"], mode=cfg["mode"],
                            rip_cost=cfg["rip_cost"], edge_margin=cfg["edge"],
                            via_base=cfg["via_base"])
            self.assertIs(cr._L, recorder.load_traced())
            cs = CScene(cr, cfg)
            apply_ml(pm, cs, random_scene(rng, nx, ny, gridrouter.make_dirs(cfg["strict"]), 5, nl))
            cap = nl * cr.NC
            cells = (ctypes.c_uint32 * cap)()
            costs = (ctypes.c_int32 * cap)()
            gridrouter._check(cr._L.rt_trace(cr._r, ctypes.addressof(cells),
                                             ctypes.addressof(costs), cap))
            for qn in range(15):
                net, src, tgt, q = random_query(rng, nx, ny, 5, pm, nl, nlev, True)
                spy = HeapSpy(cr.NC)
                saved = ref_ml.heapq
                ref_ml.heapq = spy
                try:
                    a = oracle_query(pm, net, src, tgt, q)
                finally:
                    ref_ml.heapq = saved
                b = c_query(cr, net, src, tgt, q)
                where = "scene %d (nl %d) search %d" % (sc, nl, qn)
                self.assertEqual((a, pm.last_expanded), (b, cr.last_expanded), where)
                total = cr._L.rt_trace_count(cr._r)
                self.assertEqual(list(zip(cells[:total], costs[:total])), spy.trace, where)
                n += 1
                entries += total
            gridrouter._check(cr._L.rt_trace(cr._r, None, None, 0))
        STATS["trace"] = (n, entries)


# -- 2. two layers ---------------------------------------------------------------------------
class TwoLayers(unittest.TestCase):
    def test_ml_equals_legacy_search(self):
        n = 0
        for sc in range(max(4, int(80 * SCALE))):
            rng = rng_for(65000 + sc)
            strict = sc % 2 == 1
            nx, ny = rng.randint(25, 90), rng.randint(20, 70)
            ref.configure(nx, ny, strict=strict)
            pr = ref.Router()
            cr = make_c(nx, ny, strict)
            n_nets = rng.randint(2, 8)
            ops = random_ops(rng, nx, ny, ref.DIRS, n_nets, post_snapshot=rng.random() < 0.8)
            apply(pr, ops)
            apply(cr, ops)
            for q in range(20):
                net, src, tgt, wide, goal, mc, vg, rl = random_search(rng, nx, ny, n_nets, pr, True)
                out = []
                for force in (False, True, None):
                    if force is None:           # the low-level helper, the same query
                        res = cr._search_ml(net, src, tgt, level=1 if wide else 0, via_level=1,
                                            goal=goal, max_cost=mc, via_goal=vg, relax=rl)
                    else:
                        cr._force_ml = force
                        res = cr.search(net, src, tgt, wide, goal=goal, max_cost=mc,
                                        via_goal=vg, relax=rl)
                    out.append((res, cr.last_cost, cr.last_expanded, cr.last_status,
                                cr.search_stats()))
                cr._force_ml = False
                where = "scene %d search %d" % (sc, q)
                self.assertEqual(out[0], out[1], where)
                self.assertEqual(out[0], out[2], where)
                n += 1
        STATS["two_layers"] = n

    def test_new_ml_equals_new(self):
        """rt_new_ml(2 layers, 2 levels, every via 250) builds the router rt_new builds."""
        for sc in range(max(4, int(30 * SCALE))):
            rng = rng_for(66000 + sc)
            strict = sc % 2 == 1
            nx, ny = rng.randint(25, 70), rng.randint(20, 60)
            a = make_c(nx, ny, strict)
            b = gridrouter.Router._new_ml(nx, ny, 2, 2, strict=strict, layer_cost=250,
                                          edge_margin=(0.3 + 0.15, 0.3 + 0.35))
            self.assertEqual(a.STEP, b.STEP)
            ops = random_ops(rng, nx, ny, a.DIRS, 6, post_snapshot=True)
            apply(a, ops)
            apply(b, ops)
            self.assertEqual(grids(a), grids(b), "scene %d" % sc)
            self.assertEqual(grids_ml(a), grids_ml(b))
            pr = type("P", (), {})()            # random_search reads padcell and T only
            pr.padcell, pr.T = a.padcell, a.T
            for q in range(10):
                net, src, tgt, wide, goal, mc, vg, rl = random_search(rng, nx, ny, 6, pr, True)
                ra = a.search(net, src, tgt, wide, goal=goal, max_cost=mc, via_goal=vg, relax=rl)
                rb = b.search(net, src, tgt, wide, goal=goal, max_cost=mc, via_goal=vg, relax=rl)
                self.assertEqual((ra, a.last_cost, a.last_expanded, a.last_status),
                                 (rb, b.last_cost, b.last_expanded, b.last_status))
            a.rip(1)
            b.rip(1)
            self.assertEqual(grids(a), grids(b))


# -- 3. argument checks ----------------------------------------------------------------------
class Arguments(unittest.TestCase):
    def test_new_ml_limits(self):
        new = gridrouter.Router._new_ml
        for nl, nlev in ((1, 2), (9, 2), (2, 1), (2, 9)):
            with self.assertRaises((gridrouter.RouterError, ValueError), msg=(nl, nlev)):
                new(20, 20, nl, nlev, step=[[10] * 8] * max(nl, 1),
                    layer_cost=[[1] * max(nl, 1)] * max(nl, 1), mode=["route"] * max(nl, 1))
        with self.assertRaises(ValueError):
            new(20, 20, 3, 2, mode=["route", "sideways", "route"])
        with self.assertRaises(gridrouter.RouterError):
            new(20, 20, 3, 2, mode=[0, 3, 0])
        r = new(20, 20, 8, 8)                   # the limits themselves
        self.assertEqual((len(r._grid), len(r._grid[0])), (8, 8))
        self.assertIsNone(r._L.rt_grid(r._r, 8, 0))
        self.assertIsNone(r._L.rt_grid(r._r, 0, 8))

    def test_legacy_search_refused(self):
        """rt_search only runs where it is exact: 2 layers, both route, symmetric cost."""
        cases = [dict(nl=3), dict(nl=2, layer_cost=[[0, 100], [200, 0]]),
                 dict(nl=2, mode=["route", "none"]), dict(nl=2, mode=["links", "route"])]
        for kw in cases:
            nl = kw.pop("nl")
            r = gridrouter.Router._new_ml(20, 20, nl, 2, **kw)
            r._force_ml = False
            with self.assertRaises(gridrouter.RouterError, msg=kw):
                r.search(1, {(0, 50)}, {(0, 60)}, False)
            r._force_ml = True
            self.assertIsNotNone(r.search(1, {(0, 50)}, {(0, 60)}, False)[0], kw)
        r = gridrouter.Router._new_ml(20, 20, 2, 2, layer_cost=[[0, 77], [77, 0]])
        r._force_ml = False
        self.assertIsNotNone(r.search(1, {(0, 50)}, {(1, 60)}, False)[0])

    def test_search_ml_arguments(self):
        r = gridrouter.Router._new_ml(20, 20, 3, 3)
        nc = r.NC
        bad = [dict(level=3), dict(level=-1), dict(via_level=3), dict(via_cost=-2),
               dict(max_expand=-1), dict(ban=[(3, 0)]), dict(ban=[(2, nc)]), dict(ban=[(0, -1)])]
        for kw in bad:
            with self.assertRaises(gridrouter.RouterError, msg=kw):
                r._search_ml(1, {(0, 50)}, {(0, 60)}, **kw)
        with self.assertRaises(gridrouter.RouterError):
            r._search_ml(1, {(3, 0)}, {(0, 60)})
        with self.assertRaises(gridrouter.RouterError):
            r._search_ml(1, {(0, 50)}, {(2, nc)})
        with self.assertRaises(gridrouter.RouterError):     # relax before snapshot
            r._search_ml(1, {(0, 50)}, {(0, 60)}, relax=True)
        self.assertEqual(r._L.rt_search_ml(r._r, None, None), -1)
        with self.assertRaises(ValueError):
            r._claim_disc_ml(1, 0, 5, 5, [1, 2])                 # one radius per level
        # a path from layer 0 to layer 2 with layer 1 masked out: one via, 0 -> 2
        path, nv = r._search_ml(1, {(0, 5 * 20 + 5)}, {(2, 5 * 20 + 5)}, layer_mask=0b101)
        self.assertEqual(path, [(0, 105), (2, 105)])
        self.assertEqual(r.last_cost, 250)
        # every layer banned at the target: nothing, exhausted
        self.assertEqual(r._search_ml(1, {(0, 105)}, {(2, 140)}, ban=[(2, 140)]), (None, False))
        self.assertEqual(r.last_status, 0)
        # max_expand 1: the source is expanded, then the search stops
        self.assertEqual(r._search_ml(1, {(0, 105)}, {(2, 140)}, max_expand=1), (None, False))
        self.assertEqual((r.last_status, r.last_expanded), (3, 1))
        # no_via: the other layer cannot be reached
        self.assertEqual(r._search_ml(1, {(0, 105)}, {(2, 105)}, no_via=True), (None, False))

    def test_via_cost_shifts_the_table(self):
        """A query's via_cost replaces the base (rt_set_via_base) and keeps each pair's
        extra; a pair below the base clamps at 0; the base defaults to layer_cost[0][1]."""
        m = [[0, 300, 900], [300, 0, 100], [700, 100, 0]]
        c = 5 * 20 + 5
        r = gridrouter.Router._new_ml(20, 20, 3, 2, layer_cost=m, via_base=250)
        # via_cost 50 (shift -200): 0->1 100, 0->2 700, 1->2 and 2->1 0 (clamped), 2->0 500
        for a, b, vc, want in ((0, 2, 50, 100), (0, 1, 50, 100), (2, 0, 50, 100),
                               (2, 0, 400, 700), (0, 1, 0, 50), (0, 2, None, 400)):
            path, _ = r._search_ml(1, {(a, c)}, {(b, c)}, via_cost=vc)
            self.assertEqual(r.last_cost, want, (a, b, vc))
        path, _ = r._search_ml(1, {(1, c)}, {(2, c)}, via_cost=1000)
        self.assertEqual(r.last_cost, 850)
        r = gridrouter.Router._new_ml(20, 20, 3, 2, layer_cost=m)     # base: layer_cost[0][1]
        r._search_ml(1, {(0, c)}, {(1, c)}, via_cost=20)
        self.assertEqual(r.last_cost, 20)
        r._search_ml(1, {(1, c)}, {(2, c)}, via_cost=220)
        self.assertEqual(r.last_cost, 20)
        self.assertEqual(r._L.rt_set_via_base(r._r, -1), -1)
        self.assertEqual(r._L.rt_set_via_base(None, 5), -1)
        self.assertEqual(r._L.rt_set_via_base(r._r, 0), 0)
        # the shifted cost is capped at INT32_MAX: the search then overflows (RT_ERANGE)
        r._L.rt_set_via_base(r._r, 0)
        with self.assertRaises(gridrouter.RouterError):
            r._search_ml(1, {(0, c)}, {(2, c)}, via_cost=(1 << 31) - 1)


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    names = {0: "exhausted", 1: "found", 2: "max_cost", 3: "max_expand"}
    for nl in (2, 3, 4, 6, 8):
        s = STATS.get(nl)
        if s:
            print("%d layers: %d scenes, %d searches (%d found a path, %d with a via, %d with a "
                  "via over more than one layer, %d with bans, %d with a via cost of their own, "
                  "%d of them clamping a pair at 0), %d commits, %d rips; statuses %s; "
                  "all identical to ref_router_ml"
                  % (nl, s["scenes"], s["searches"], s["found"], s["vias"], s["far_vias"],
                     s["banned"], s["via_cost"], s["clamped"], s["commits"], s["rips"],
                     ", ".join("%s %d" % (names[k], v) for k, v in sorted(s["status"].items()))))
    if "trace" in STATS:
        print("trace hook at 3 and 8 layers: %d searches, %d entries, identical to the oracle's "
              "first pops" % STATS["trace"])
    if "two_layers" in STATS:
        print("2 layers: %d searches, rt_search_ml identical to rt_search (path, cost, new_via, "
              "expanded, status, heap statistics)" % STATS["two_layers"])
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
