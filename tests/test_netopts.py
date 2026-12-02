# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Per-net settings (set_net) and the per-search no_via / via_cost options (RQ-7.1).

1. set_net / net_settings: defaults, None leaves a setting, -1 resets the via cost,
   argument checks.
2. The via-cost rule: a net's via cost replaces the router's base via_cost and keeps each
   layer pair's extra (layer_cost matrix and per_layer forms), clamped at 0.
3. Precedence: an explicit search / route_net argument wins over the net's setting; None
   takes it.
4. The legacy path: with nothing set, search and route_net call rt_search exactly as before
   (also with settings on other nets, and with explicit defaults).
5. route_net with per-net settings at 2, 4 and 8 layers against tests/ref_router_ml.py:
   grids, bookkeeping, log, failures and rips after every net; no via of a no_via net.
6. drop_to_plane on a no_via net (reason "no_via", nothing searched), the no_path reason
   of a no_via net, and commit / add_via on a no_via net (allowed, see README).

Run: python3 tests/test_netopts.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import unittest

from common import SCALE, first_diff_ml, grids_ml, gridrouter, rng_for
import ref_router_ml as ref_ml
from test_layers import CallSpy, bookkeeping_ml, make_board_ml, random_layers
from test_ripup import make_board, route_board

STATS = {}


def router(nx=60, ny=40, **kw):
    kw.setdefault("edge_margin", None)
    return gridrouter.Router(nx, ny, 0.1, **kw)


# -- 1. set_net ------------------------------------------------------------------------------
class SetNet(unittest.TestCase):
    def test_settings(self):
        r = router()
        self.assertEqual(r.net_settings(5), {"no_via": False, "via_cost": -1, "max_rips": -1})
        r.set_net(5, no_via=True)
        self.assertEqual(r.net_settings(5), {"no_via": True, "via_cost": -1, "max_rips": -1})
        r.set_net(5, via_cost=40)                   # None leaves no_via as it is
        self.assertEqual(r.net_settings(5), {"no_via": True, "via_cost": 40, "max_rips": -1})
        r.set_net(5)
        self.assertEqual(r.net_settings(5), {"no_via": True, "via_cost": 40, "max_rips": -1})
        r.set_net(5, via_cost=-1)
        self.assertEqual(r.net_settings(5), {"no_via": True, "via_cost": -1, "max_rips": -1})
        r.set_net(5, no_via=False)
        self.assertEqual(r._netopts, {})            # back at the defaults: no entry
        s = r.net_settings(6)
        s["no_via"] = True                          # a copy
        self.assertEqual(r.net_settings(6)["no_via"], False)
        r.set_net(7, via_cost=0)
        r.set_net(7, via_cost=(1 << 31) - 1)
        r.set_net(7, via_cost=12.0)
        self.assertEqual(r.net_settings(7)["via_cost"], 12)
        for kw in (dict(no_via=1), dict(no_via="yes"), dict(via_cost=-2), dict(via_cost=1 << 31),
                   dict(via_cost=2.5), dict(via_cost=True), dict(via_cost="5")):
            with self.assertRaises(ValueError, msg=kw):
                r.set_net(7, **kw)
        self.assertEqual(r.net_settings(7)["via_cost"], 12)     # a refused call changes nothing
        for net in ("1", 1.0, True, None):
            with self.assertRaises(ValueError, msg=repr(net)):
                r.set_net(net, no_via=True)
        for kw in (dict(no_via=0), dict(via_cost=-5)):
            with self.assertRaises(ValueError, msg=kw):
                r.search(1, {(0, 100)}, {(0, 120)}, False, **kw)
            with self.assertRaises(ValueError, msg=kw):
                r.route_net(1, "A", [(1.0, 1.0, (0,), [(0, 100)], "A.0")], False, 0, **kw)

    def test_settings_survive_snapshot_and_rip(self):
        r = router()
        r.set_net(3, no_via=True, via_cost=7)
        r.snapshot()
        r.rip(3)
        r.rebuild(["x"])
        self.assertEqual(r.net_settings(3), {"no_via": True, "via_cost": 7, "max_rips": -1})


# -- 2. the via-cost rule ----------------------------------------------------------------------
class ViaCostRule(unittest.TestCase):
    def test_two_layers(self):
        """At 2 layers with the default layer_cost the net's via cost is the cost of a via."""
        nx = 60
        c = 10 * nx + 10
        for kw in ({}, {"layers": [{}, {}]}, {"layer_cost": 250}):
            r = router(nx, **kw)
            r.search(1, {(0, c)}, {(1, c)}, False)
            self.assertEqual(r.last_cost, 250, kw)
            for vc in (0, 30, 1000):
                r.set_net(1, via_cost=vc)
                r.search(1, {(0, c)}, {(1, c)}, False)
                self.assertEqual(r.last_cost, vc, kw)

    def test_matrix_and_per_layer(self):
        nx = 40
        c = 10 * nx + 10
        # per_layer: layer_cost[a][b] = via_cost + e[a] + e[b]; a net's 30 replaces the 100
        r = router(nx, 30, layers=[{}] * 4, via_cost=100, layer_cost={"per_layer": [0, 5, 50, 0]})
        r.set_net(1, via_cost=30)
        for a, b, want in ((0, 1, 35), (0, 2, 80), (1, 2, 85), (0, 3, 30)):
            r.search(1, {(a, c)}, {(b, c)}, False)
            self.assertEqual(r.last_cost, want, (a, b))
            r.search(2, {(a, c)}, {(b, c)}, False)            # net 2: the table
            self.assertEqual(r.last_cost, want + 70, (a, b))
        # a matrix: the base is the via_cost argument; pairs below it clamp at 0
        m = [[0, 100, 900], [100, 0, 400], [600, 400, 0]]
        r = router(nx, 30, layers=[{}] * 3, via_cost=250, layer_cost=m)
        r.set_net(1, via_cost=0)
        for a, b, want in ((0, 1, 0), (1, 2, 150), (0, 2, 150), (2, 0, 150)):
            r.search(1, {(a, c)}, {(b, c)}, False)
            self.assertEqual(r.last_cost, want, (a, b))
        r.set_net(1, via_cost=500)
        r.search(1, {(0, c)}, {(2, c)}, False)
        self.assertEqual(r.last_cost, 350 + 650)            # 0 -> 1 -> 2, not 0 -> 2 (1150)
        self.assertEqual(r.layer_cost, m)                   # the table itself is unchanged


# -- 3. precedence -----------------------------------------------------------------------------
class Precedence(unittest.TestCase):
    def test_search(self):
        nx = 60
        c = 10 * nx + 10
        r = router(nx)
        r.set_net(1, via_cost=40)
        for kw, want in (({}, 40), ({"via_cost": None}, 40), ({"via_cost": -1}, 250),
                         ({"via_cost": 7}, 7)):
            r.search(1, {(0, c)}, {(1, c)}, False, **kw)
            self.assertEqual(r.last_cost, want, kw)
        r.set_net(1, no_via=True)
        self.assertEqual(r.search(1, {(0, c)}, {(1, c)}, False), (None, False))
        self.assertEqual(r.last_status, 0)
        path, _ = r.search(1, {(0, c)}, {(1, c)}, False, no_via=False)
        self.assertEqual((path, r.last_cost), ([(0, c), (1, c)], 40))
        path, _ = r.search(1, {(0, c)}, {(1, c)}, False, no_via=False, via_cost=-1)
        self.assertEqual(r.last_cost, 250)
        self.assertEqual(r.search(2, {(0, c)}, {(1, c)}, False, no_via=True), (None, False))
        # via_goal with no_via ends only at a target
        path, nv = r.search(1, {(0, c)}, {(0, c + 5)}, False, via_goal=True)
        self.assertEqual((path[-1], nv), ((0, c + 5), False))
        path, nv = r.search(2, {(0, c)}, {(0, c + 5)}, False, via_goal=True)
        self.assertEqual((path, nv), ([(0, c)], True))

    def test_route_net(self):
        nx = 60

        def board(**kw):
            r = router(nx, **kw)
            r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
            r.add_pad(1, (1,), 4.0, 3.0, 3.95, 2.95, 4.05, 3.05, 0)
            r.snapshot()
            return r, [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
                       (4.0, 3.0, (1,), [(1, 30 * nx + 40)], "A.1")]
        r, pads = board()
        r.route_net(1, "A", pads, False, 0)
        self.assertEqual((r.failed, len(r.vias[1])), ([], 1))
        r, pads = board()
        r.set_net(1, no_via=True)
        r.route_net(1, "A", pads, False, 0)
        self.assertEqual(r.failed, [("A", "A.1")])
        self.assertEqual(r.vias.get(1, set()), set())
        reason, detail = r.failures[("A", "A.1")]
        self.assertEqual(reason, "no_path")
        self.assertIn("no_via", detail)
        r.route_net(1, "A", pads, False, 0, no_via=False)   # the argument wins
        self.assertEqual((r.failed, len(r.vias[1])), ([], 1))
        self.assertEqual(r.failures, {})
        r, pads = board()
        r.route_net(1, "A", pads, False, 0, no_via=True)    # without a setting
        self.assertEqual(r.failed, [("A", "A.1")])
        self.assertIn("no_via", r.failures[("A", "A.1")][1])
        # pads on both layers: the per-net via cost decides between running each direction
        # on its preferred layer (two vias' worth of layer changes) and staying on one layer
        layers_used = {}
        for vc in (0, 5000):
            r = router(nx, strict=True)
            for cx, cy in ((1.0, 1.0), (4.0, 3.0)):
                r.add_pad(1, (0, 1), cx, cy, cx - 0.05, cy - 0.05, cx + 0.05, cy + 0.05, 0)
            r.snapshot()
            r.set_net(1, via_cost=vc)
            r.route_net(1, "A", [(1.0, 1.0, (0, 1), [(0, 10 * nx + 10), (1, 10 * nx + 10)], "A.0"),
                                 (4.0, 3.0, (0, 1), [(0, 30 * nx + 40), (1, 30 * nx + 40)],
                                  "A.1")], False, 0)
            self.assertEqual(r.failed, [])
            layers_used[vc] = {c[0] for c in r.log["A"][0][1]}
        self.assertEqual(len(layers_used[0]), 2)
        self.assertEqual(len(layers_used[5000]), 1)


# -- 4. the legacy path ------------------------------------------------------------------------
class Legacy(unittest.TestCase):
    def test_rt_search_when_nothing_is_set(self):
        r = router()
        if r._force_ml:                     # GRIDROUTER_FORCE_ML=1: every search is general
            self.skipTest("GRIDROUTER_FORCE_ML=1")
        spy = r._L = CallSpy(r._L)
        nx = r.NX
        a, b = 5 * nx + 5, 20 * nx + 30
        r.search(1, {(0, a)}, {(1, b)}, False)
        r.search(1, {(0, a)}, {(1, b)}, False, no_via=False, via_cost=-1)
        r.set_net(2, no_via=True, via_cost=10)              # another net
        r.search(1, {(0, a)}, {(1, b)}, False)
        r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
        r.add_pad(1, (1,), 4.0, 3.0, 3.95, 2.95, 4.05, 3.05, 0)
        r.snapshot()
        pads = [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
                (4.0, 3.0, (1,), [(1, 30 * nx + 40)], "A.1")]
        r.route_net(1, "A", pads, False, 0)
        self.assertEqual(spy.calls, {"rt_search": 4, "rt_search_ml": 0})
        r.set_net(1, via_cost=10)
        r.search(1, {(0, a)}, {(1, b)}, False)
        r.search(1, {(0, a)}, {(1, b)}, False, via_cost=-1)     # explicitly the router's
        self.assertEqual(spy.calls, {"rt_search": 5, "rt_search_ml": 1})
        r._L = spy.L

    def test_route_net_calls_search_as_before(self):
        """With nothing set, route_net calls search with exactly the arguments of before (a
        caller's search wrapper with the old signature keeps working)."""
        r = router()
        nx = r.NX
        calls = []
        orig = r.search

        def search(net, sources, targets, wide, goal=None, max_cost=None, via_goal=False,
                   relax=False):
            calls.append((goal, relax))
            return orig(net, sources, targets, wide, goal, max_cost, via_goal, relax)
        r.search = search
        r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
        r.add_pad(1, (0,), 4.0, 3.0, 3.95, 2.95, 4.05, 3.05, 0)
        r.snapshot()
        r.route_net(1, "A", [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
                             (4.0, 3.0, (0,), [(0, 30 * nx + 40)], "A.1")], False, 0)
        self.assertEqual(r.failed, [])
        self.assertEqual(len(calls), 1)


# -- 5. route_net against the oracle -----------------------------------------------------------
class RefNets(ref_ml.Router):
    """The oracle's route_net with a net's settings applied to its searches (the oracle's own
    route_net is not changed: only the search arguments it passes are filled in)."""

    def __init__(self, opts):
        super().__init__()
        self.opts = opts

    def search(self, net, sources, targets, wide, **kw):
        nv, vc = self.opts.get(net, (False, -1))
        kw.setdefault("no_via", nv)
        if vc >= 0:
            kw.setdefault("via_cost", vc)
        return super().search(net, sources, targets, wide, **kw)


def random_opts(rng, nets):
    opts = {}
    for net in nets:
        x = rng.random()
        nv = x < 0.3
        vc = rng.choice([0, 50, 120, 400, 900]) if rng.random() < 0.45 else -1
        if nv or vc >= 0:
            opts[net] = (nv, vc)
    return opts


class VsOracle(unittest.TestCase):
    def run_layers(self, nl, n_boards, seed0):
        st = STATS.setdefault(nl, dict(boards=0, nets=0, no_via=0, via_cost=0, vias=0,
                                       no_via_failed=0, rips=0))
        for k in range(n_boards):
            rng = rng_for(seed0 + k)
            strict = rng.random() < 0.3
            base = rng.choice([150, 250, 400])
            if nl == 2:
                nx, ny = rng.randint(70, 110), rng.randint(50, 80)
                c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, via_cost=base)
                ref_ml.configure(nx, ny, strict=strict, max_rips=25, via_cost=base)
                pads, blocks = make_board(seed0 + k, strict, nx, ny, rng.randint(4, 9))
            else:
                nx, ny = rng.randint(75, 110), rng.randint(55, 80)
                layers, cost = random_layers(rng, nl)
                c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, via_cost=base,
                                      layers=layers, layer_cost=cost)
                ref_ml.configure(nx, ny, strict=strict, max_rips=25, nl=nl, step=c.STEP,
                                 layer_cost=c.layer_cost, mode=c.layer_modes, via_cost=base)
                routable = [l for l in range(nl) if c.layer_modes[l] != "none"]
                pads, blocks = make_board_ml(seed0 + k, strict, nx, ny, rng.randint(4, 9), nl,
                                             routable)
            c.on_warning = lambda kind, payload: None     # the rip budget may run out
            gnd = max(p[1] for p in pads)           # the plane net: no settings
            opts = random_opts(rng, sorted({p[1] for p in pads} - {gnd}))
            for net, (nv, vc) in opts.items():
                c.set_net(net, no_via=nv, via_cost=vc)
            p = RefNets(opts)
            where = "nl=%d board %d" % (nl, k)
            states = []
            for r in (p, c):
                trace = []

                def chk(step, name, ripped, r=r, trace=trace):
                    trace.append((step, name, list(ripped), grids_ml(r), bookkeeping_ml(r),
                                  {n: list(v) for n, v in r.log.items()}, list(r.failed), r.rips))
                route_board(r, nx, pads, blocks, chk)
                states.append(trace)
            self.assertEqual(len(states[0]), len(states[1]), where)
            for a, b in zip(states[0], states[1]):
                if a != b:
                    d = first_diff_ml(a[3], b[3], nx, nl)
                    self.fail("%s step %r: %s" % (where, a[0], d or "bookkeeping differs"))
            for net, (nv, vc) in opts.items():
                if nv:
                    self.assertEqual(c.vias.get(net, set()), set(), "%s net %d" % (where, net))
                    for (name, label), (reason, detail) in c.failures.items():
                        if any(pp[0] == name and pp[1] == net for pp in pads) and \
                                reason in ("no_path", "rips_skipped"):
                            self.assertIn("no_via", detail)
                            st["no_via_failed"] += 1
            st["boards"] += 1
            st["nets"] += len(states[0])
            st["no_via"] += sum(nv for nv, _ in opts.values())
            st["via_cost"] += sum(vc >= 0 for _, vc in opts.values())
            st["vias"] += sum(len(v) for v in c.vias.values())
            st["rips"] += c.rips

    def test_2_layers(self):
        self.run_layers(2, max(3, int(20 * SCALE)), 81000)

    def test_4_layers(self):
        self.run_layers(4, max(3, int(14 * SCALE)), 82000)

    def test_8_layers(self):
        self.run_layers(8, max(2, int(6 * SCALE)), 83000)


# -- 6. drop_to_plane, commit and add_via on a no_via net --------------------------------------
class NoViaCalls(unittest.TestCase):
    def test_drop_to_plane(self):
        nx = 60
        r = router(nx)
        r.add_pad(9, (0,), 2.0, 2.0, 1.85, 1.85, 2.15, 2.15, 0)
        pad = [2.0, 2.0, (0,), [(0, 20 * nx + 20)], "GND.0"]
        r.set_net(9, no_via=True)
        spy = r._L = CallSpy(r._L)
        r.last_expanded = -7
        self.assertFalse(r.drop_to_plane(9, "GND", pad, set()))
        self.assertEqual(spy.calls, {"rt_search": 0, "rt_search_ml": 0})   # nothing searched
        r._L = spy.L
        self.assertEqual(r.last_expanded, -7)
        self.assertEqual(r.failed, [("GND", "GND.0")])
        self.assertEqual(r.failure_reasons()[0][0], "no_via")
        self.assertEqual((r.vias, r.edges), ({}, {}))
        r.set_net(9, no_via=False)
        self.assertTrue(r.drop_to_plane(9, "GND", pad, set()))
        self.assertEqual(len(r.vias[9]), 1)

    def test_commit_and_add_via_allowed(self):
        """no_via governs searches; commit and add_via lay what the caller gives them."""
        nx = 60
        r = router(nx)
        r.set_net(1, no_via=True)
        r.commit(1, [(0, 10 * nx + 10), (1, 10 * nx + 10), (1, 10 * nx + 11)], False, 0)
        r.add_via(1, 30, 30, 0)
        self.assertEqual(r.vias[1], {(10, 10), (30, 30)})


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    for nl in (2, 4, 8):
        s = STATS.get(nl)
        if s:
            print("%d layers: %d boards, %d route_net calls, %d no_via nets, %d nets with a via "
                  "cost, %d vias, %d failed pads of no_via nets named no_via, %d rip-ups; every "
                  "step identical to ref_router_ml, no via on a no_via net"
                  % (nl, s["boards"], s["nets"], s["no_via"], s["via_cost"], s["vias"],
                     s["no_via_failed"], s["rips"]))
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
