# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""The N-layer router: Router(layers=..., layer_cost=...).

1. Per-layer step rows: preferred direction (x, y or none), wrong-way and diagonal factors;
   make_step with its old arguments gives the old rows.
2. Layer modes: a "none" layer is never on a path, but vias claim it and are checked
   against it.
3. layer_cost: one number, a matrix (also asymmetric) or {"per_layer": [...]}; argument
   checks.
4. Vias at 8 layers: a via claims every layer, and a claim on any one layer keeps vias out.
5. route_net, drop_to_plane, rebuild and rip end to end at 4 and 8 layers against the oracle
   tests/ref_router_ml.py: grids, bookkeeping, log, failures and rip-ups after every net.
6. The 2-level calls (claim_rect, claim_disc, block_cells, owners, path_free) on any layer;
   block_rect and the edge frame on every layer; add_pad on any layers.
7. layers=None is the router of before: rt_search, the same grid buffers; a 2-layer router
   built with layers= gives the same results through rt_search_ml.

Run: python3 tests/test_layers.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import ctypes
import unittest

from common import (SCALE, BLOCK, bookkeeping, first_diff_ml, grids, grids_ml, gridrouter,
                    pad_cells, rng_for)
import ref_router_ml as ref_ml
from test_ripup import make_board, route_board

STATS = {}


class CallSpy:
    """Stands in for a router's library: counts rt_search / rt_search_ml calls."""

    def __init__(self, L):
        self.L = L
        self.calls = {"rt_search": 0, "rt_search_ml": 0}

    def __getattr__(self, name):
        f = getattr(self.L, name)
        if name in self.calls:
            def call(*a):
                self.calls[name] += 1
                return f(*a)
            return call
        return f


def router(nx=60, ny=40, **kw):
    kw.setdefault("edge_margin", None)
    return gridrouter.Router(nx, ny, 0.1, **kw)


# -- 1. step rows ----------------------------------------------------------------------------
class Steps(unittest.TestCase):
    def test_make_step(self):
        for strict in (False, True):
            dirs = gridrouter.make_dirs(strict)
            for ww, dg in ((1.6, 1.2), (3.0, 1.0), (2.0, 1.5)):
                old = []                    # the formula of before, inline
                for along_x in (True, False):
                    old.append([int(round(c * (dg if dx and dy else 1.0 if (dx if along_x else dy)
                                               else ww))) for dx, dy, c in dirs])
                self.assertEqual(gridrouter.make_step(dirs, ww, dg), old)
                self.assertEqual(gridrouter.make_step(dirs, ww, dg, ("x", "y")), old)
        dirs = gridrouter.make_dirs(False)
        rows = gridrouter.make_step(dirs, [3.0, 1.6, 2.0], [1.0, 1.2, 1.5], ("y", None, "x"))
        self.assertEqual(rows, [[30, 30, 10, 10, 14, 14, 14, 14],
                                [10, 10, 10, 10, 17, 17, 17, 17],
                                [10, 10, 20, 20, 21, 21, 21, 21]])
        with self.assertRaises(ValueError):
            gridrouter.make_step(dirs, 1.6, 1.2, ("x", "z"))
        with self.assertRaises(ValueError):
            gridrouter.make_step(dirs, [1.6], 1.2, ("x", "y"))

    def test_router_rows(self):
        r = router(strict=True, layers=[{}, {"wrong_way": 5.0}, {"dir": None},
                                        {"dir": "x", "diagonal": 2.0}])
        self.assertEqual(r.STEP, [[10, 10, 30, 30], [50, 50, 10, 10], [10, 10, 10, 10],
                                  [10, 10, 30, 30]])
        r = router(layers=[{}, {}, {}], wrong_way=2.0, diagonal=1.5)
        self.assertEqual(r.STEP, gridrouter.make_step(r.DIRS, 2.0, 1.5, ("x", "y", "x")))
        r = router(layers=[{}, {}, {}], step=[[10] * 8, [11] * 8, [12] * 8])
        self.assertEqual(r.STEP, [[10] * 8, [11] * 8, [12] * 8])
        with self.assertRaises(ValueError):
            router(layers=[{}, {}, {}], step=[[10] * 8, [11] * 8])

    def test_search_costs(self):
        """Along / across the preferred direction, and a via to the layer that runs the
        right way when that is cheaper."""
        nx = 60
        r = router(nx, 40, strict=True, via_cost=250,
                   layers=[{"dir": "x"}, {"dir": "y"}, {"dir": None}, {"dir": "y", "wrong_way": 5.0}])
        a, b = 5 * nx + 5, 5 * nx + 25              # 20 cells along x
        for layer, cost in ((0, 200), (1, 600), (2, 200), (3, 1000)):
            path, _ = r._search_ml(1, {(layer, a)}, {(layer, b)}, layer_mask=1 << layer)
            self.assertEqual({c[0] for c in path}, {layer})
            self.assertEqual(r.last_cost, cost, layer)
        # 30 cells along y on layer 0 (wrong way, 900): two vias to layer 1 or 2 (300 + 500) win
        c, d = 5 * nx + 5, 35 * nx + 5
        path, _ = r.search(1, {(0, c)}, {(0, d)}, False)
        self.assertEqual(r.last_cost, 800)
        self.assertIn(path[1][0], (1, 2))
        r2 = router(nx, 40, strict=True, via_cost=250, layers=[{"dir": "x"}, {"dir": "x"}])
        r2.search(1, {(0, c)}, {(0, d)}, False)
        self.assertEqual(r2.last_cost, 900)


# -- 2. layer modes --------------------------------------------------------------------------
class Modes(unittest.TestCase):
    def test_none_layers(self):
        nx = 60
        r = router(nx, 40, layers=[{}, {"mode": "none"}, {"mode": "none"}, {}])
        self.assertEqual(r.layer_modes, ["route", "none", "none", "route"])
        a, b = 10 * nx + 10, 30 * nx + 40
        r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
        r.add_pad(1, (3,), 4.0, 3.0, 3.95, 2.95, 4.05, 3.05, 0)
        r.snapshot()
        pads = [(1.0, 1.0, (0,), [(0, a)], "A.0"), (4.0, 3.0, (3,), [(3, b)], "A.1")]
        self.assertEqual(r.route_net(1, "A", pads, False, 0), [])
        self.assertEqual(r.failed, [])
        path = r.log["A"][0][1]
        self.assertEqual({c[0] for c in path}, {0, 3})
        (i, j), = r.vias[1]
        v = j * nx + i
        for layer in range(4):                      # the via claims the none layers too
            self.assertEqual(r.T[layer][v], 1, layer)
            self.assertEqual(r.W[layer][v], 1, layer)
        self.assertEqual(r.edges[1][1], set())
        self.assertEqual(r.edges[1][2], set())
        # a target on a none layer cannot be reached; a source there is not a state
        self.assertEqual(r.search(2, {(0, 20 * nx + 5)}, {(1, 20 * nx + 30)}, False), (None, False))
        self.assertEqual(r.last_status, 0)
        self.assertEqual(r.search(2, {(1, 20 * nx + 5)}, {(0, 20 * nx + 30)}, False), (None, False))
        # a claim on a none layer keeps vias out of that cell
        c = 20 * nx + 20
        self.assertTrue(r.via_ok(c, 2))
        r.claim_disc(3, 2, 20, 20, 0, 0)
        self.assertFalse(r.via_ok(c, 2))
        self.assertTrue(r.via_ok(c, 3))
        path, _ = r.search(2, {(0, c)}, {(3, c)}, False)
        self.assertNotIn((3, c), path[1:2])        # the via moved off the claimed cell
        self.assertGreater(r.last_cost, 250)

    def test_links_is_route(self):
        """A links layer without a plane and with a link_max longer than the board is
        searched exactly like a route layer (tests/test_links.py tests the links)."""
        nx = 50
        out = []
        for spec in ({"mode": "route"}, {"mode": "links", "link_max": 1000.0}):
            r = router(nx, 40, layers=[{}, spec, {}])
            r.block_rect(2.0, 0.0, 2.2, 3.5)
            r.claim_rect(BLOCK, (0, 2), 1.0, 0.5, 1.2, 3.9, 0.0, 0.0)
            out.append((r.search(1, {(0, 5 * nx + 5)}, {(2, 30 * nx + 40)}, False, goal=(40, 30)),
                        r.last_cost, r.last_expanded))
        self.assertEqual(out[0], out[1])


# -- 3. layer_cost ---------------------------------------------------------------------------
class LayerCost(unittest.TestCase):
    def test_forms(self):
        r = router(layers=[{}] * 3, via_cost=100, layer_cost=70)
        self.assertEqual(r.layer_cost, [[70] * 3] * 3)
        m = [[0, 10, 500], [20, 0, 30], [600, 40, 0]]
        r = router(layers=[{}] * 3, layer_cost=m)
        self.assertEqual(r.layer_cost, m)
        r = router(layers=[{}] * 4, via_cost=100, layer_cost={"per_layer": [0, 5, 50, 0]})
        self.assertEqual(r.layer_cost, [[100 + a + b for b in (0, 5, 50, 0)] for a in (0, 5, 50, 0)])
        r = router(layers=[{}] * 3, via_cost=123)
        self.assertEqual(r.layer_cost, [[123] * 3] * 3)
        r = router(layer_cost=[[0, 100], [300, 0]])        # 2 layers, general router
        self.assertTrue(r._ml)
        self.assertEqual(r.layer_names, ["F.Cu", "B.Cu"])
        for bad in ([[0, 1], [1, 0]], [[0, 1, 2]] * 2 + [[0, 1]], -1, 2.5, 1 << 31,
                    {"per_layer": [1, 2]}, {"each": [1, 2, 3]}, [[0, -1, 0]] * 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                router(layers=[{}] * 3, layer_cost=bad)

    def test_search_uses_the_matrix(self):
        nx = 40
        m = [[0, 400, 900, 300], [400, 0, 400, 900], [900, 400, 0, 400], [700, 900, 400, 0]]
        r = router(nx, 30, layers=[{}] * 4, layer_cost=m)
        c = 10 * nx + 10
        for a, b, cost in ((0, 3, 300), (3, 0, 700), (0, 2, 700), (1, 3, 700), (2, 0, 800)):
            path, _ = r.search(1, {(a, c)}, {(b, c)}, False)
            self.assertEqual(r.last_cost, cost, (a, b))
            self.assertEqual(path[0], (a, c))
            self.assertEqual(path[-1], (b, c))
        # without layer 0 the way 1 -> 0 -> 3 is gone: 1 -> 2 -> 3; and a search's own
        # via_cost replaces the base via_cost (250) and keeps each pair's extra: 0 -> 3
        # costs 50 + 300 - 250
        r._search_ml(1, {(1, c)}, {(3, c)}, layer_mask=0b1110)
        self.assertEqual(r.last_cost, 800)
        r._search_ml(1, {(0, c)}, {(3, c)}, via_cost=50)
        self.assertEqual(r.last_cost, 100)
        r.search(1, {(0, c)}, {(3, c)}, False, via_cost=50)
        self.assertEqual(r.last_cost, 100)


# -- 4. vias at 8 layers ---------------------------------------------------------------------
class Vias(unittest.TestCase):
    def test_eight_layers(self):
        nx, ny = 60, 50
        r = router(nx, ny, layers=[{}] * 8)
        self.assertEqual(r.layer_names, ["F.Cu"] + ["In%d.Cu" % k for k in range(1, 7)] + ["B.Cu"])
        i, j = 30, 25
        r.add_via(1, i, j, 0)
        for layer in range(8):
            for level, rad in ((0, r.r_via[0]), (1, r.r_via[1])):
                g = r._grid[level][layer]
                for dx, dy in gridrouter.disc(rad):
                    self.assertEqual(g[(j + dy) * nx + i + dx], 1, (layer, level, dx, dy))
                self.assertEqual(g[j * nx + i + rad + 1], 0)
        for dx, dy in gridrouter.disc(r.r_via_space):
            self.assertTrue(r.novia[(j + dy) * nx + i + dx])
        # a claim on any one layer keeps vias of other nets out
        for layer in range(8):
            q = router(nx, ny, layers=[{}] * 8)
            q.claim_disc(2, layer, 10, 10, 0, 0)
            self.assertFalse(q.via_ok(10 * nx + 10, 1), layer)
            self.assertTrue(q.via_ok(10 * nx + 10, 2), layer)
            self.assertTrue(q.via_ok(10 * nx + 11, 1), layer)
        # route F.Cu to B.Cu: one via, cleared on all 8 layers
        r = router(nx, ny, layers=[{}] * 8)
        r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
        r.add_pad(1, (7,), 4.0, 3.0, 3.95, 2.95, 4.05, 3.05, 0)
        r.snapshot()
        r.route_net(1, "A", [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
                             (4.0, 3.0, (7,), [(7, 30 * nx + 40)], "A.1")], False, 0)
        self.assertEqual(r.failed, [])
        (vi, vj), = r.vias[1]
        self.assertTrue(all(r.W[layer][vj * nx + vi] == 1 for layer in range(8)))
        segs, vias = r.routes()
        self.assertEqual(sorted({s[0] for s in segs}), [0, 7])
        self.assertEqual(vias, [(vi * 0.1, vj * 0.1, 1)])
        r.rebuild(["A"])                            # ripped: every layer clean again
        self.assertTrue(all(r.W[layer][vj * nx + vi] == 0 for layer in range(8)))
        self.assertEqual(r.vias, {})


# -- 5. route_net and friends against ref_router_ml --------------------------------------------
def make_board_ml(seed, strict, nx, ny, n_nets, nl, routable):
    """Random pads on random router layers (or all of them, like a through-hole pad); the
    format of test_ripup.make_board."""
    rng = rng_for(seed)
    W, H = (nx - 1) * 0.1, (ny - 1) * 0.1
    pads = []
    for k in range(n_nets):
        name = "N%d" % (k + 1)
        power = 3 if rng.random() < 0.15 else 1 if rng.random() < 0.2 else 0
        for _ in range(rng.randint(2, 4)):
            hw, hh = rng.choice([(0.15, 0.4), (0.4, 0.15), (0.3, 0.3), (0.6, 0.6)])
            cx = round(rng.uniform(1.2, W - 1.2), 2)
            cy = round(rng.uniform(1.2, H - 1.2), 2)
            x = rng.random()
            if x < 0.2:
                layers = tuple(range(nl))
            elif x < 0.7:
                layers = (rng.choice((0, nl - 1)),)
            else:
                layers = (rng.choice(routable),)
            pads.append((name, k + 1, layers, cx, cy, (cx - hw, cy - hh, cx + hw, cy + hh), power))
    for _ in range(rng.randint(2, 5)):
        cx, cy = round(rng.uniform(1.2, W - 1.2), 2), round(rng.uniform(1.2, H - 1.2), 2)
        pads.append(("GND", n_nets + 1, (0,), cx, cy, (cx - 0.3, cy - 0.3, cx + 0.3, cy + 0.3), 0))
    blocks = []
    if rng.random() < 0.5:
        x0, y0 = rng.uniform(0, W - 2), rng.uniform(0, H - 2)
        blocks.append((x0, y0, x0 + rng.uniform(0.5, 2), y0 + rng.uniform(0.5, 2)))
    return pads, blocks


def random_layers(rng, nl):
    layers = []
    for k in range(nl):
        spec = {"dir": rng.choice(["x", "y", None]) if 0 < k < nl - 1 else "xy"[k % 2]}
        if rng.random() < 0.3:
            spec["wrong_way"] = rng.choice([1.2, 2.0, 3.0])
        if rng.random() < 0.2:
            spec["diagonal"] = rng.choice([1.0, 1.5])
        if 0 < k < nl - 1 and rng.random() < 0.25:
            spec["mode"] = rng.choice(["none", "links"])
            if spec["mode"] == "links":     # unbounded, no plane: searched as a route layer
                spec["link_max"] = 1000.0
        layers.append(spec)
    x = rng.random()
    if x < 0.3:
        cost = rng.choice([150, 250, 400])
    elif x < 0.6:
        cost = {"per_layer": [rng.choice([0, 0, 40, 120]) for _ in range(nl)]}
    else:
        cost = [[0 if a == b else rng.randint(100, 600) for b in range(nl)] for a in range(nl)]
    return layers, cost


class VsOracle(unittest.TestCase):
    def run_layers(self, nl, n_boards, seed0):
        st = STATS.setdefault(nl, dict(boards=0, nets=0, vias=0, inner=0, rips=0, failed=0,
                                       expanded=0))
        for k in range(n_boards):
            rng = rng_for(seed0 + k)
            strict = rng.random() < 0.3
            nx, ny = rng.randint(75, 110), rng.randint(55, 80)
            layers, cost = random_layers(rng, nl)
            c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, layers=layers,
                                  layer_cost=cost)
            ref_ml.configure(nx, ny, strict=strict, max_rips=25, nl=nl, step=c.STEP,
                             layer_cost=c.layer_cost, mode=c.layer_modes)
            p = ref_ml.Router()
            routable = [l for l in range(nl) if c.layer_modes[l] != "none"]
            pads, blocks = make_board_ml(seed0 + k, strict, nx, ny, rng.randint(4, 9), nl, routable)
            where = "nl=%d board %d" % (nl, k)
            states = []
            for r in (p, c):
                trace = []

                def chk(step, name, ripped, r=r, trace=trace):
                    trace.append((step, name, list(ripped), grids_ml(r), bookkeeping_ml(r),
                                  {n: list(v) for n, v in r.log.items()}, list(r.failed), r.rips))
                route_board(r, nx, pads, blocks, chk)
                names = sorted(r.log)
                r.rebuild(names[:2] + ["no such net"])
                trace.append(("rebuild", grids_ml(r), bookkeeping_ml(r), sorted(r.log),
                              list(r.failed), r.rips))
                states.append(trace)
            self.assertEqual(len(states[0]), len(states[1]), where)
            for a, b in zip(states[0], states[1]):
                if a != b:
                    d = first_diff_ml(a[3], b[3], nx, nl) if a[0] != "rebuild" else \
                        first_diff_ml(a[1], b[1], nx, nl)
                    self.fail("%s step %r: %s" % (where, a[0], d or "bookkeeping differs"))
            st["boards"] += 1
            st["nets"] += len(states[0]) - 1
            st["rips"] += c.rips
            st["failed"] += len(c.failed)
            for net, vs in c.vias.items():
                st["vias"] += len(vs)
            st["inner"] += sum(bool(e) for d in c.edges.values() for l, e in d.items()
                               if 0 < l < nl - 1)

    def test_4_layers(self):
        self.run_layers(4, max(3, int(16 * SCALE)), 71000)

    def test_8_layers(self):
        self.run_layers(8, max(2, int(6 * SCALE)), 72000)


def bookkeeping_ml(r):
    """bookkeeping() for any number of layers: edges keep their empty layers too, so that
    the oracle's {layer: set()} per net is compared as it is."""
    return ({n: {l: set(s) for l, s in d.items()} for n, d in r.edges.items()},
            {n: sorted(s) for n, s in r.stubs.items() if s},
            {n: set(s) for n, s in r.vias.items() if s}, dict(r.ewidth))


# -- 6. the 2-level calls on any layer ------------------------------------------------------------
class Calls(unittest.TestCase):
    def test_any_layer(self):
        nx, ny = 50, 40
        r = gridrouter.Router(nx, ny, 0.1, layers=[{}] * 6)
        m0 = int(r._edge_m[0])
        for layer in range(6):                      # the edge frame on every layer and level
            self.assertEqual(r.T[layer][0], BLOCK)
            self.assertEqual(r.W[layer][(ny - 1) * nx + nx - 1], BLOCK)
            self.assertEqual(r.T[layer][m0 * nx + m0], 0)
        r.block_rect(1.0, 1.0, 1.3, 1.3)
        for layer in range(6):
            self.assertEqual(r.T[layer][11 * nx + 11], BLOCK)
            self.assertEqual(r.W[layer][11 * nx + 11], BLOCK)
        self.assertTrue(r.novia[11 * nx + 11])
        r.claim_rect(3, (4,), 2.0, 2.0, 2.2, 2.2, 0.0, 0.1)
        self.assertEqual((r.T[4][21 * nx + 21], r.T[3][21 * nx + 21], r.W[4][19 * nx + 21]),
                         (3, 0, 3))
        r.block_cells(5, 30, 30, 31, 31, levels=(1,))
        self.assertEqual((r.T[5][30 * nx + 30], r.W[5][31 * nx + 31], r.W[4][30 * nx + 30]),
                         (0, BLOCK, 0))
        r.add_pad(4, (2, 5), 3.0, 1.0, 2.95, 0.95, 3.05, 1.05, 0)
        self.assertEqual(sorted(r.padcell[4]), [(2, 10 * nx + 30), (5, 10 * nx + 30)])
        r.snapshot()
        r.claim_disc(6, 3, 20, 25, 1, 2)
        r.commit(7, [(5, 25 * nx + 30), (5, 25 * nx + 31)], False, 0)
        cells = [(3, 25 * nx + 21), (5, 25 * nx + 30)]
        self.assertEqual(r.owners(0, cells), {6, 7})
        self.assertEqual(r.owners(1, [(3, 23 * nx + 20)]), {6})
        self.assertEqual(r.owners(0, [(3, 23 * nx + 20)]), set())
        self.assertFalse(r.path_free(0, cells, 6))
        self.assertTrue(r.path_free(0, cells[:1], 6))
        r.rip(6)
        self.assertEqual(r.T[3][25 * nx + 20], 0)
        for bad in (lambda: r.claim_disc(1, 6, 5, 5, 1, 1), lambda: r.block_cells(6, 1, 1, 2, 2),
                    lambda: r.claim_rect(1, (6,), 1.0, 1.0, 1.1, 1.1, 0, 0),
                    lambda: r.search(1, {(6, 5)}, {(0, 9)}, False)):
            with self.assertRaises(gridrouter.RouterError):
                bad()

    def test_argument_checks(self):
        for bad in ([{}], [{}] * 9, [{"name": "A"}, {"name": "A"}], [{"mode": "none"}] * 2,
                    [{}, {"colour": "red"}], [{}, {"dir": "z"}], [{}, {"mode": "plane"}],
                    [{}, "B.Cu"], {"name": "F.Cu"}, [{}, {"wrong_way": -1}], [{}, {"name": ""}]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                gridrouter.Router(20, 20, layers=bad)


# -- 7. layers=None is the router of before --------------------------------------------------------
class Legacy(unittest.TestCase):
    def test_default_router(self):
        r = gridrouter.Router(40, 30)
        self.assertFalse(r._ml)
        self.assertEqual((r.NL, r.layer_names, r.layer_modes, r.layer_cost),
                         (2, ["F.Cu", "B.Cu"], ["route", "route"], [[250, 250], [250, 250]]))
        L = r._L
        for level, views in ((0, r.T), (1, r.W)):
            self.assertEqual(len(views), 2)
            for k in range(2):
                self.assertEqual(ctypes.addressof(views[k]), L.rt_grid(r._r, level, k))
        for level, views in ((0, r.hardT), (1, r.hardW)):
            for k in range(2):
                self.assertEqual(ctypes.addressof(views[k]), L.rt_hard(r._r, level, k))
        if not r._force_ml:                     # GRIDROUTER_FORCE_ML=1 sends it to rt_search_ml
            spy = r._L = CallSpy(L)
            r.search(1, {(0, 5 * 40 + 5)}, {(1, 20 * 40 + 30)}, False)
            self.assertEqual(spy.calls, {"rt_search": 1, "rt_search_ml": 0})
            r._L = L
        q = gridrouter.Router(40, 30, layers=[{}, {}])
        spy = q._L = CallSpy(q._L)
        q.search(1, {(0, 5 * 40 + 5)}, {(1, 20 * 40 + 30)}, False)
        self.assertEqual(spy.calls, {"rt_search": 0, "rt_search_ml": 1})
        q._L = spy.L

    def test_two_layer_general_router_same_results(self):
        """Router(layers=[{}, {}]) (rt_new_ml, rt_search_ml) routes boards exactly like
        Router() (rt_new, rt_search): every search, grid and bookkeeping step."""
        n = 0
        for k in range(max(2, int(12 * SCALE))):
            strict = k % 2 == 1
            rng = rng_for(73000 + k)
            nx, ny = rng.randint(60, 110), rng.randint(40, 80)
            pads, blocks = make_board(73000 + k, strict, nx, ny, rng.randint(5, 12))
            runs = []
            for kw in ({}, {"layers": [{}, {}]}, {"layer_cost": 250}):
                r = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, **kw)
                log = []
                orig = r.search

                def search(*a, **kw2):
                    res = orig(*a, **kw2)
                    log.append((res, r.last_cost, r.last_expanded, r.last_status))
                    return res
                r.search = search
                steps = []
                route_board(r, nx, pads, blocks,
                            lambda step, name, ripped, r=r: steps.append(
                                (name, ripped, grids(r), bookkeeping(r), list(r.failed), r.rips)))
                runs.append((log, steps, r.routes()))
            self.assertEqual(runs[0], runs[1], "board %d" % k)
            self.assertEqual(runs[0], runs[2], "board %d" % k)
            n += len(runs[0][0])
        STATS["legacy_searches"] = n


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    for nl in (4, 8):
        s = STATS.get(nl)
        if s:
            print("%d layers: %d boards, %d route_net calls, %d vias, %d inner-layer edge sets, "
                  "%d rip-ups, %d failed pads; every step identical to ref_router_ml"
                  % (nl, s["boards"], s["nets"], s["vias"], s["inner"], s["rips"], s["failed"]))
    if "legacy_searches" in STATS:
        print("2 layers through rt_search_ml: %d searches identical to the default router"
              % STATS["legacy_searches"])
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
