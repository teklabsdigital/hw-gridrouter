"""Search status, failure reasons, fallbacks and the rip budget warning (milestone M0); the
per-net rip budget set_net(max_rips=), the net_rip_budget and rip_cycle warnings and their
recording (milestone M12).

The reports add attributes and never change a route, the failed list, the log or the rip
count (the oracle tests in test_search.py and test_ripup.py run with them in place).  A
per-net budget changes routing only once it is reached (NetBudget checks the unreached case
against the oracle).
"""
import unittest
import warnings

from common import SCALE, gridrouter, make_c, pad_cells, rng_for


def pad(r, net, layers, cx, cy, label, hw=0.15, hh=0.15, power=0):
    """add_pad, and the route_net / drop_to_plane pad entry with its free cells."""
    box = (cx - hw, cy - hh, cx + hw, cy + hh)
    r.add_pad(net, layers, cx, cy, *box, power)
    return [cx, cy, layers, pad_cells(r, net, layers, box, r.NX), label]


def ring(r, i0, j0, i1, j1, layers=(0, 1), levels=(0, 1)):
    """BLOCK the one-cell border of the cell rectangle i0..i1 x j0..j1."""
    for layer in layers:
        r.block_cells(layer, i0, j0, i1, j0, levels)
        r.block_cells(layer, i0, j1, i1, j1, levels)
        r.block_cells(layer, i0, j0, i0, j1, levels)
        r.block_cells(layer, i1, j0, i1, j1, levels)


class Status(unittest.TestCase):
    def test_values(self):
        r = make_c(60, 40, False)
        nx = r.NX
        L, h = r._L, r._r
        a, b = (0, 20 * nx + 10), (0, 20 * nx + 40)
        self.assertIsNone(r.last_status)
        self.assertIsNotNone(r.search(1, {a}, {b}, False)[0])
        self.assertEqual((r.last_status, L.rt_last_status(h)), (1, 1))
        self.assertIsNone(r.search(1, {a}, {b}, False, max_cost=50)[0])
        self.assertEqual((r.last_status, L.rt_last_status(h)), (2, 2))
        self.assertIsNotNone(r.search(1, {a}, {b}, False, max_cost=10 ** 6)[0])
        self.assertEqual(r.last_status, 1)
        # b walled in on both layers: every reachable state is expanded
        ring(r, 37, 17, 43, 23)
        self.assertIsNone(r.search(1, {a}, {b}, False)[0])
        self.assertEqual((r.last_status, L.rt_last_status(h)), (0, 0))
        # with a bound far above anything reachable: still exhausted, not stopped
        self.assertIsNone(r.search(1, {a}, {b}, False, max_cost=10 ** 6)[0])
        self.assertEqual((r.last_status, L.rt_last_status(h)), (0, 0))
        # an error leaves no status
        with self.assertRaises(gridrouter.RouterError):
            r.search(1, {(0, 10 ** 6)}, {b}, False)
        self.assertIsNone(r.last_status)
        # via_goal: found at a via site
        self.assertTrue(r.search(1, {a}, set(), False, via_goal=True)[1])
        self.assertEqual(r.last_status, 1)


class Reasons(unittest.TestCase):
    def two_pads(self, r, target_cells, net=1, wide=False):
        p0 = pad(r, net, (0,), 1.5, 2.0, "A.0")
        p1 = [4.0, 2.0, (0,), target_cells, "A.1"]
        return r.route_net(net, "A", [p0, p1], wide, 0)

    def reason(self, r):
        self.assertEqual(len(r.failed), 1)
        self.assertEqual(r.failure_reasons(), [r.failures[r.failed[0]]])
        return r.failures[r.failed[0]]

    def test_target_blocked_edge_pad_permanent(self):
        r = make_c(60, 40, False)
        nx = r.NX
        r.snapshot()
        self.two_pads(r, [(0, 2 * nx + 40)])                  # inside the edge frame
        self.assertEqual(self.reason(r), ("target_blocked", "edge"))

        r = make_c(60, 40, False)
        other = pad(r, 2, (0,), 4.0, 2.0, "B.0")
        r.snapshot()
        self.two_pads(r, other[3])                          # another net's pad cells
        self.assertEqual(self.reason(r), ("target_blocked", "pad (net 2)"))

        r = make_c(60, 40, False)
        r.block_cells(0, 38, 18, 42, 22)
        r.snapshot()
        self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(self.reason(r), ("target_blocked", "permanent"))

        r = make_c(60, 40, False)
        r.block_cells(0, 38, 18, 42, 22)
        self.two_pads(r, [])                                # no free cells: the centre is looked at
        self.assertEqual(self.reason(r), ("target_blocked", "no pad cells; centre held by permanent"))

    def test_target_blocked_by_net_and_rip_failed(self):
        def board(max_rips):
            r = make_c(60, 40, False, max_rips=max_rips)
            nx = r.NX
            r.snapshot()
            # net 5's copper, laid outside route_net: not in log, so it is never ripped
            r.commit(5, [(0, 20 * nx + k) for k in range(35, 46)], False, 0)
            return r, nx
        r, nx = board(0)                                    # no rip-up: the live grid counts
        self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(self.reason(r), ("target_blocked", "net 5"))
        self.assertEqual(r.rips, 0)

        r, nx = board(400)                                  # rip-up tried, net 5 cannot be ripped
        ripped = self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(ripped, [])
        self.assertEqual(self.reason(r), ("rip_failed", "path still held by net 5"))
        self.assertEqual(r.rips, 2)                          # both relaxed attempts ran

    def test_no_path_and_rips_skipped(self):
        def board(snap, **kw):
            r = make_c(60, 40, False, **kw)
            ring(r, 36, 16, 44, 24)
            if snap:
                r.snapshot()
            return r, r.NX
        r, nx = board(True)
        self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(self.reason(r),
                         ("no_path", "no path at 0.20 mm, not even through other nets' copper"))
        r, nx = board(True)
        self.two_pads(r, [(0, 20 * nx + 40)], wide=True)
        self.assertEqual(self.reason(r), (
            "no_path", "no path at 0.50 mm or at the fallback 0.20 mm, not even through other "
                       "nets' copper"))
        r, nx = board(False)
        self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(self.reason(r), ("rips_skipped", "no snapshot() yet; no path at 0.20 mm"))
        r, nx = board(True, max_rips=3)
        r.rips = 3
        self.two_pads(r, [(0, 20 * nx + 40)])
        self.assertEqual(self.reason(r), ("rips_skipped",
                                          "rip-up budget used up (3 of 3); no path at 0.20 mm"))

    def test_drop_to_plane(self):
        def board(gap):
            r = make_c(60, 40, False)
            p = pad(r, 3, (0,), 2.0, 2.0, "G.0", hw=0.1, hh=0.1)
            # the pad's no-via margin covers cells 15..26: a ring just outside leaves no via site
            ring(r, 14, 14, 27, 27)
            if gap:                                     # open on T only: a thin track gets out
                for layer in (0, 1):
                    for j in range(19, 22):
                        r.T[layer][j * r.NX + 27] = 0
            r.snapshot()
            return r, p
        r, p = board(False)
        self.assertFalse(r.drop_to_plane(3, "G", p, set()))
        self.assertEqual(r.last_status, 0)
        self.assertEqual(self.reason(r), ("no_path", "no via site or joined copper reachable at "
                                                     "0.50 mm or 0.20 mm"))
        self.assertEqual(r.fallbacks, [])

        r, p = board(True)
        self.assertTrue(r.drop_to_plane(3, "G", p, set()))
        self.assertEqual(r.failed, [])
        self.assertEqual(r.fallbacks, [("G", "G.0", True, False)])

        r = make_c(60, 40, False)
        p = pad(r, 3, (0,), 2.0, 2.0, "G.0", hw=0.1, hh=0.1)
        r.snapshot()
        self.assertFalse(r.drop_to_plane(3, "G", p, set(), max_cost=5))
        self.assertEqual(r.last_status, 2)
        self.assertEqual(self.reason(r), ("search_limit", "max_cost 5 reached"))
        r.failed = []
        self.assertFalse(r.drop_to_plane(3, "G", [2.0, 2.0, (0,), [], "G.1"], set()))
        self.assertEqual(self.reason(r)[0], "target_blocked")
        self.assertTrue(self.reason(r)[1].startswith("no pad cells"))

    def test_route_net_fallback(self):
        r = make_c(80, 40, False)
        # a wall across the board on both layers, with a gap free on T only
        for layer in (0, 1):
            r.block_cells(layer, 38, 0, 42, 17)
            r.block_cells(layer, 38, 23, 42, r.NY - 1)
            r.block_cells(layer, 38, 18, 42, 22, levels=(1,))
        p0 = pad(r, 1, (0,), 2.0, 2.0, "A.0")
        p1 = pad(r, 1, (0,), 6.0, 2.0, "A.1")
        r.snapshot()
        self.assertEqual(r.route_net(1, "A", [p0, p1], True, 0), [])
        self.assertEqual(r.failed, [])
        self.assertEqual(r.fallbacks, [("A", "A.1", True, False)])
        self.assertFalse(r.log["A"][0][2])
        # thin from the start: no fallback
        r.rip(1)
        r.log.pop("A")
        r.route_net(1, "A", [p0, p1], False, 0)
        self.assertEqual(len(r.fallbacks), 1)

    def test_caller_entries(self):
        r = make_c(60, 40, False)
        nx = r.NX
        r.block_cells(0, 38, 18, 42, 22)
        r.snapshot()
        self.two_pads(r, [(0, 20 * nx + 40)])
        own = r.failures[("A", "A.1")]
        r.failed.append(("time budget", "B", 7))          # as the dongle does
        r.failed.append(("A", "A.1 (rewritten)"))         # as pcblib does
        r.failed.append("odd")
        r.failed.append(([], "unhashable"))
        r.failed.append(())
        self.assertEqual(r.failure_reasons(), [own] + [("caller", "")] * 5)
        r.failed = [f for f in r.failed if f and f[:1] != ("A",)]      # a caller filter
        self.assertEqual(len(r.failure_reasons()), len(r.failed))
        self.assertNotIn(own, r.failure_reasons())
        # route_net of the same name drops its old entries, as it does in failed
        r.route_net(1, "A", [pad(r, 1, (0,), 1.5, 3.0, "A.0"), pad(r, 1, (0,), 2.5, 3.0, "A.1")],
                    False, 0)
        self.assertNotIn(("A", "A.1"), r.failures)


def walls(max_rips):
    """Nets V (top to bottom) and N (left to right) on F.Cu only: each one's track
    cuts the board in two, so each has to rip the other.  B.Cu is blocked."""
    r = make_c(60, 40, False, max_rips=max_rips)
    r.block_cells(1, 0, 0, r.NX - 1, r.NY - 1)
    v = [pad(r, 2, (0,), 3.0, 0.8, "V.0", 0.2, 0.2), pad(r, 2, (0,), 3.0, 3.1, "V.1", 0.2, 0.2)]
    n = [pad(r, 1, (0,), 0.8, 2.0, "N.0", 0.2, 0.2), pad(r, 1, (0,), 5.1, 2.0, "N.1", 0.2, 0.2)]
    r.snapshot()
    return r, v, n


class BudgetWarning(unittest.TestCase):
    def run_walls(self, max_rips, queue=None):
        r, v, n = walls(max_rips)
        r.queue_remaining = queue
        seen = []
        r.on_warning = lambda kind, payload: seen.append((kind, dict(payload), r.rips))
        steps = []
        for name, net, pads in (("V", 2, v), ("N", 1, n), ("V", 2, v), ("N", 1, n)):
            ripped = r.route_net(net, name, pads, False, 0)
            steps.append((name, ripped, r.rips, len(seen), list(r.failed)))
        return r, seen, steps

    def test_fires_once_at_the_exact_step(self):
        r, seen, steps = self.run_walls(2, queue=7)
        self.assertEqual([s[:4] for s in steps], [("V", [], 0, 0), ("N", ["V"], 1, 0),
                                                  ("V", ["N"], 2, 1), ("N", [], 2, 1)])
        self.assertEqual(seen, [("rip_budget", {"name": "V", "rips": 2, "max_rips": 2,
                                                "queue_remaining": 7}, 2)])
        self.assertEqual(r.warnings, [("rip_budget", {"name": "V", "rips": 2, "max_rips": 2,
                                                      "queue_remaining": 7})])
        # the last N could not rip: its failure says so
        self.assertEqual(r.failed, [("N", "N.1")])
        self.assertEqual(r.failure_reasons()[0][0], "rips_skipped")
        self.assertTrue(r.failure_reasons()[0][1].startswith("rip-up budget used up (2 of 2)"))

    def test_callable_queue(self):
        q = []
        r, seen, _ = self.run_walls(1, queue=lambda: len(q) + 40)
        self.assertEqual(seen, [("rip_budget", {"name": "N", "rips": 1, "max_rips": 1,
                                                "queue_remaining": 40}, 1)])

    def test_not_when_caller_sets_rips(self):
        r, v, n = walls(5)
        seen = []
        r.on_warning = lambda kind, payload: seen.append(kind)
        r.route_net(2, "V", v, False, 0)
        r.rips = r.MAX_RIPS
        r.route_net(1, "N", n, False, 0)
        self.assertEqual((seen, r.warnings, r.rips), ([], [], 5))
        self.assertEqual(r.failure_reasons()[0][0], "rips_skipped")
        r.rips = r.MAX_RIPS + 3                             # above the budget: nothing either
        r.route_net(1, "N", n, False, 0)
        self.assertEqual(seen, [])

    def test_no_warning_below_budget(self):
        # (the third rip closes the V <-> N cycle a second time: a rip_cycle warning, M12)
        r, seen, steps = self.run_walls(4)
        self.assertEqual([s[0] for s in seen], ["rip_cycle"])
        self.assertEqual(steps[-1][2], 3)                     # one rip short of the budget
        r, seen, steps = self.run_walls(3)                  # the same run reaches a budget of 3
        seen = [s for s in seen if s[0] != "rip_cycle"]
        self.assertEqual([(s[0], s[2]) for s in seen], [("rip_budget", 3)])
        self.assertEqual(seen[0][1]["name"], "N")

    def test_default_goes_through_warnings_warn(self):
        self.assertTrue(issubclass(gridrouter.GridrouterWarning, UserWarning))
        self.assertIn("GridrouterWarning", gridrouter.__all__)
        r, v, n = walls(1)
        r.route_net(2, "V", v, False, 0)
        with warnings.catch_warnings(record=True) as got:
            warnings.simplefilter("always")
            r.route_net(1, "N", n, False, 0)
        self.assertEqual(len(got), 1)
        self.assertIs(got[0].category, gridrouter.GridrouterWarning)
        self.assertIn("rip-up budget used up (1 of 1 rips) while routing N", str(got[0].message))
        self.assertIn("queue remaining unknown", str(got[0].message))
        self.assertEqual(len(r.warnings), 1)

    def test_deterministic(self):
        a = self.run_walls(2, queue=3)
        b = self.run_walls(2, queue=3)
        self.assertEqual(a[1:], b[1:])
        self.assertEqual((a[0].warnings, a[0].failures, a[0].fallbacks, a[0].failed, a[0].log),
                         (b[0].warnings, b[0].failures, b[0].fallbacks, b[0].failed, b[0].log))


def walls_run(r, v, n, order):
    """route_net V (net 2) and N (net 1) in order; returns [(name, ripped, rips, the box of
    the cells of its new path that other nets held before the call, or None)]."""
    out = []
    pads = {"V": (2, v), "N": (1, n)}
    for name in order:
        net, ps = pads[name]
        out.append(routed(r, net, name, ps))
    return out


def routed(r, net, name, pads):
    """route_net, and the expected rip-cycle box of the call: the cells of its new path on
    F.Cu that other nets' copper held on T before the call (the boards here are F.Cu only,
    and every net has two pads: one path per call)."""
    before = list(r.T[0])
    ripped = r.route_net(net, name, pads, False, 0)
    box = None
    if ripped and name in r.log:
        cells = [idx for layer, idx in r.log[name][0][1]
                 if layer == 0 and before[idx] not in (0, net)]
        if cells:
            xs, ys = [c % r.NX for c in cells], [c // r.NX for c in cells]
            box = (min(xs), min(ys), max(xs), max(ys))
    return name, ripped, r.rips, box


def mm_box(boxes, g=0.1):
    return tuple(round(x * g, 6) for x in (min(b[0] for b in boxes), min(b[1] for b in boxes),
                                           max(b[2] for b in boxes), max(b[3] for b in boxes)))


def hub(max_rips=400):
    """Three nets on F.Cu (B.Cu and everything outside the rooms blocked): a hub room H and
    three side rooms joined to it by one-cell doors d1 (left), d2 (top) and d3 (right).
    A runs S1 -> S2 (doors d1, d2), B runs S2 -> S3 (d2, d3) and C runs S3 -> S1 (d3, d1):
    each door is shared by two nets, so routing A, B, C with rip-up goes round
    B rips A, C rips B, A rips C, B rips A, ..."""
    r = make_c(100, 60, False, max_rips=max_rips)
    nx = r.NX
    r.block_cells(0, 0, 0, nx - 1, r.NY - 1)
    r.block_cells(1, 0, 0, nx - 1, r.NY - 1)
    rooms = [(35, 30, 64, 54),                          # H
             (5, 30, 29, 54), (30, 42, 34, 42),         # S1, d1
             (35, 8, 64, 24), (50, 25, 50, 29),         # S2, d2
             (70, 30, 94, 54), (65, 42, 69, 42)]        # S3, d3
    for i0, j0, i1, j1 in rooms:
        for j in range(j0, j1 + 1):
            for i in range(i0, i1 + 1):
                r.T[0][j * nx + i] = r.W[0][j * nx + i] = 0
    pads = {"A": (1, [pad(r, 1, (0,), 1.0, 3.6, "A.0"), pad(r, 1, (0,), 4.0, 1.4, "A.1")]),
            "B": (2, [pad(r, 2, (0,), 6.0, 1.4, "B.0"), pad(r, 2, (0,), 9.0, 3.6, "B.1")]),
            "C": (3, [pad(r, 3, (0,), 9.0, 4.8, "C.0"), pad(r, 3, (0,), 1.0, 4.8, "C.1")])}
    r.snapshot()
    return r, pads


def hub_run(r, pads, steps):
    """The route_all loop (ripped nets go back on the queue) from the queue A, B, C."""
    queue, out = ["A", "B", "C"], []
    for _ in range(steps):
        if not queue:
            break
        name = queue.pop(0)
        out.append(routed(r, pads[name][0], name, pads[name][1]))
        for v in out[-1][1]:
            if v not in queue:
                queue.append(v)
    return out


class NetBudget(unittest.TestCase):
    """set_net(net, max_rips=N): a rip budget of the net's own (M12, RQ-5.3)."""

    def test_settings(self):
        r = make_c(30, 20, False)
        self.assertEqual(r.net_settings(4), {"no_via": False, "via_cost": -1, "max_rips": -1})
        r.set_net(4, max_rips=3)
        r.set_net(4, via_cost=9)                            # None leaves the budget
        self.assertEqual(r.net_settings(4), {"no_via": False, "via_cost": 9, "max_rips": 3})
        r.set_net(4, max_rips=0)
        self.assertEqual(r.net_settings(4)["max_rips"], 0)
        for bad in (-2, 1.5, True, "3", 1 << 31):
            with self.assertRaises(ValueError):
                r.set_net(4, max_rips=bad)
        self.assertEqual(r.net_settings(4)["max_rips"], 0)  # a refused call changes nothing
        r.set_net(4, max_rips=-1, via_cost=-1)              # back to the defaults: no entry
        self.assertEqual(r._netopts, {})

    def test_stops_the_nets_rips_and_says_why(self):
        r, v, n = walls(400)
        r.set_net(2, max_rips=1)                            # V: one rip-up of its own
        r.queue_remaining = 5
        seen = []
        r.on_warning = lambda kind, payload: seen.append((kind, dict(payload), r.rips))
        steps = walls_run(r, v, n, ["V", "N", "V", "N", "V"])
        self.assertEqual([s[:3] for s in steps], [("V", [], 0), ("N", ["V"], 1), ("V", ["N"], 2),
                                                  ("N", ["V"], 3), ("V", [], 3)])
        budget = [s for s in seen if s[0] == "net_rip_budget"]
        self.assertEqual(budget, [("net_rip_budget", {"name": "V", "net": 2, "rips": 1,
                                                      "max_rips": 1, "queue_remaining": 5}, 2)])
        # V's last call: no relaxed search, the reason names the net's budget
        self.assertEqual(r.failed, [("V", "V.1")])
        self.assertEqual(r.failure_reasons(), [(
            "rips_skipped", "net rip budget used up (1 of 1); no path at 0.20 mm")])
        # the count is the net's: N ripped V (rebuild) in between and it did not start again
        self.assertEqual(r._nrips, {1: 2, 2: 1})
        # N has no budget of its own: it goes on ripping V
        self.assertEqual(routed(r, 1, "N", n)[:3], ("N", [], 3))   # V is not routed: nothing
        self.assertEqual(routed(r, 2, "V", v)[:3], ("V", [], 3))   # V still fails, no rip
        r.set_net(2, max_rips=2)                            # a larger budget: one more rip-up
        self.assertEqual(routed(r, 2, "V", v)[:3], ("V", ["N"], 4))
        self.assertEqual([s[1]["rips"] for s in seen if s[0] == "net_rip_budget"], [1, 2])
        self.assertEqual(routed(r, 1, "N", n)[:3], ("N", ["V"], 5))
        # only the global budget word for the global budget
        self.assertNotIn("rip_budget", [s[0] for s in seen])

    def test_snapshot_starts_the_count_again(self):
        r, v, n = walls(400)
        r.set_net(2, max_rips=1)
        r.on_warning = lambda kind, payload: None
        walls_run(r, v, n, ["V", "N", "V", "N"])
        self.assertEqual(r._nrips, {1: 2, 2: 1})
        for net in (1, 2):                                  # back to the pads only
            r.rip(net)
        r.log.clear()
        r.snapshot()
        self.assertEqual(r._nrips, {})
        steps = walls_run(r, v, n, ["V", "N", "V", "N", "V"])
        self.assertEqual([s[:3] for s in steps], [("V", [], 0), ("N", ["V"], 1), ("V", ["N"], 2),
                                                  ("N", ["V"], 3), ("V", [], 3)])

    def test_zero_budget(self):
        r, v, n = walls(400)
        r.set_net(1, max_rips=0)                            # N may never rip
        seen = []
        r.on_warning = lambda kind, payload: seen.append(kind)
        steps = walls_run(r, v, n, ["V", "N"])
        self.assertEqual([s[:3] for s in steps], [("V", [], 0), ("N", [], 0)])
        self.assertEqual(seen, [])                          # never reached by a rip-up: no warning
        self.assertEqual(r.failure_reasons(), [(
            "rips_skipped", "net rip budget used up (0 of 0); no path at 0.20 mm")])

    def test_global_budget_named_first(self):
        r, v, n = walls(1)
        r.set_net(2, max_rips=1)
        r.set_net(1, max_rips=0)                            # N: both budgets used up below
        seen = []
        r.on_warning = lambda kind, payload: seen.append(kind)
        walls_run(r, v, n, ["N", "V", "N"])                 # V's own rip is the router's last
        self.assertEqual(seen, ["rip_budget", "net_rip_budget"])
        self.assertTrue(r.failure_reasons()[0][1].startswith("rip-up budget used up (1 of 1)"))

    def test_unreached_budgets_identical_to_the_oracle(self):
        """Every net with a budget it never reaches, and the default router: both identical
        to the oracle after every route_net call (and the rip-cycle report changes nothing)."""
        from test_ripup import make_board, route_board
        from common import bookkeeping, grids, make_pair
        total = 0
        for k in range(max(2, int(3 * SCALE))):
            strict = k % 2 == 1
            rng = rng_for(41000 + k)
            nx, ny = rng.randint(70, 110), rng.randint(50, 80)
            pads, blocks = make_board(41000 + k, strict, nx, ny, rng.randint(8, 14))
            pr, cr = make_pair(nx, ny, strict, max_rips=10)
            cb = make_c(nx, ny, strict, max_rips=10)
            for c in (cr, cb):
                c.on_warning = lambda kind, payload: None
            for net in range(1, 20):
                cb.set_net(net, max_rips=1000)
            runs = []
            for r in (pr, cr, cb):
                trace = []
                route_board(r, nx, pads, blocks, lambda s, name, ripped, r=r: trace.append(
                    (s, name, list(ripped), grids(r), bookkeeping(r), list(r.log),
                     list(r.failed), r.rips)))
                runs.append(trace)
            self.assertEqual(runs[1], runs[0], "board %d: default router vs oracle" % k)
            self.assertEqual(runs[2], runs[0], "board %d: unreached budgets vs oracle" % k)
            self.assertEqual(cb.warnings, cr.warnings)
            self.assertNotIn("net_rip_budget", [w[0] for w in cb.warnings])
            total += cr.rips
        self.assertGreater(total, 0, "no rip-up happened")

    def test_reached_budgets_bound_every_net(self):
        from test_ripup import make_board, route_board
        for k in range(max(2, int(4 * SCALE))):
            rng = rng_for(42000 + k)
            nx, ny = rng.randint(70, 110), rng.randint(50, 80)
            pads, blocks = make_board(42000 + k, False, nx, ny, rng.randint(10, 14))
            r = make_c(nx, ny, False, max_rips=25)
            seen = []
            r.on_warning = lambda kind, payload: seen.append((kind, dict(payload)))
            for net in range(1, 20):
                r.set_net(net, max_rips=1)
            route_board(r, nx, pads, blocks)
            self.assertTrue(all(c <= 1 for c in r._nrips.values()), r._nrips)
            self.assertEqual(sum(r._nrips.values()), r.rips)
            warned = [p["net"] for kind, p in seen if kind == "net_rip_budget"]
            self.assertEqual(sorted(warned), sorted(n for n, c in r._nrips.items() if c == 1))


class RipCycle(unittest.TestCase):
    """The rip_cycle warning (M12, RQ-5.4): a report only."""

    def cycles(self, r):
        return [p for kind, p in r.warnings if kind == "rip_cycle"]

    def test_two_nets(self):
        r, v, n = walls(400)
        r.on_warning = lambda kind, payload: None
        steps = walls_run(r, v, n, ["V", "N", "V", "N", "V", "N", "V", "N"])
        self.assertEqual([s[1] for s in steps], [[], ["V"], ["N"], ["V"], ["N"], ["V"], ["N"],
                                                 ["V"]])
        got = self.cycles(r)
        # N rips V, V rips N (the cycle closes once), N rips V (twice): reported then, once
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0], {"nets": [1, 2], "names": ["N", "V"], "name": "N", "rips": 3,
                                  "area": mm_box([steps[2][3], steps[3][3]])})
        x0, y0, x1, y1 = got[0]["area"]
        self.assertTrue(x0 <= 3.0 <= x1 and y0 <= 2.0 <= y1)    # where V and N cross

    def test_three_nets(self):
        r, pads = hub()
        r.on_warning = lambda kind, payload: None
        steps = hub_run(r, pads, 10)
        self.assertEqual([(s[0], s[1]) for s in steps[:6]], [
            ("A", []), ("B", ["A"]), ("C", ["B"]), ("A", ["C"]), ("B", ["A"]), ("C", ["B"])])
        got = self.cycles(r)
        self.assertEqual(len(got), 1)
        # B rips A, C rips B, A rips C (closed once), B rips A (twice): its three edges' boxes
        self.assertEqual(got[0], {"nets": [1, 2, 3], "names": ["A", "B", "C"], "name": "B",
                                  "rips": 4, "area": mm_box([s[3] for s in steps[2:5]])})
        self.assertFalse([w for w in r.warnings if w[0] != "rip_cycle"])

    def test_no_cycle(self):
        # a rip-up chain that never comes back: N rips V, and V is not routed again
        r, v, n = walls(400)
        walls_run(r, v, n, ["V", "N", "N"])
        self.assertEqual((r.rips, self.cycles(r)), (1, []))
        # the hub with C never routed: B rips A, A rips B (one closure only), then nothing
        r, pads = hub()
        out = [routed(r, pads[x][0], x, pads[x][1]) for x in ("A", "B", "A")]
        self.assertEqual([s[1] for s in out], [[], ["A"], ["B"]])
        self.assertEqual((r.rips, self.cycles(r)), (2, []))

    def test_window_and_snapshot(self):
        r = make_c(30, 20, False)
        r.on_warning = lambda kind, payload: None
        box = (1, 1, 2, 2)
        r._rip_cycles(1, "A", [("B", 2)], box)              # A rips B
        r._rip_cycles(2, "B", [("A", 1)], box)              # B rips A: closed once
        for k in range(gridrouter._RIP_CYCLE_WINDOW - 1):   # unrelated rip-ups fill the window
            r._rip_cycles(10 + k, "X", [("Y", 200 + k)], box)
        r._rip_cycles(1, "A", [("B", 2)], box)              # B -> A has left the window
        self.assertEqual(self.cycles(r), [])
        r._rip_cycles(2, "B", [("A", 1)], (0, 5, 1, 6))     # closed again within the window
        self.assertEqual(self.cycles(r), [{"nets": [1, 2], "names": ["A", "B"], "name": "B",
                                           "rips": 0, "area": (0.0, 0.1, 0.2, 0.6)}])
        r._rip_cycles(1, "A", [("B", 2)], box)              # again: not reported again
        self.assertEqual(len(self.cycles(r)), 1)
        r.snapshot()                                        # the history starts again
        self.assertIsNone(r._rc)
        r._rip_cycles(1, "A", [("B", 2)], box)
        r._rip_cycles(2, "B", [("A", 1)], box)
        r._rip_cycles(1, "A", [("B", 2)], box)
        self.assertEqual(len(self.cycles(r)), 2)

    def test_only_cycles_with_a_new_net(self):
        """A cycle all of whose nets an earlier rip_cycle warning named is not reported: a
        thrashing board gives one warning per net brought in, not one per subset."""
        r = make_c(30, 20, False)
        r.on_warning = lambda kind, payload: None
        box = (1, 1, 2, 2)

        def twice(*ring):                   # ring[0] rips ring[1] ... rips ring[0], two rounds
            for _ in range(2):
                for a, b in zip(ring, ring[1:] + ring[:1]):
                    r._rip_cycles(a, "n%d" % a, [("n%d" % b, b)], box)
        twice(1, 2)
        twice(1, 2, 3)                      # brings in net 3: reported
        twice(2, 3)                         # nets 2 and 3 named already: not reported
        twice(3, 1)                         # nor this one
        twice(4, 3)                         # net 4 is new
        self.assertEqual([p["nets"] for p in self.cycles(r)], [[1, 2], [1, 2, 3], [3, 4]])

    def test_default_message(self):
        r, v, n = walls(400)
        walls_run(r, v, n, ["V", "N", "V"])
        with warnings.catch_warnings(record=True) as got:
            warnings.simplefilter("always")
            walls_run(r, v, n, ["N"])
        self.assertEqual(len(got), 1)
        self.assertIs(got[0].category, gridrouter.GridrouterWarning)
        self.assertIn("nets 1 (N), 2 (V) rip each other again (while routing N, rips 3)",
                      str(got[0].message))

    def test_deterministic_and_report_only(self):
        a, pa = hub()
        b, pb = hub()
        a.on_warning = lambda kind, payload: None
        b.on_warning = lambda kind, payload: None
        hub_run(a, pa, 9)
        hub_run(b, pb, 9)
        self.assertEqual(a.warnings, b.warnings)
        # the detector reads only: the same run with it stubbed out gives the same routes
        c, pc = hub()
        c._rip_cycles = lambda *args: None
        hub_run(c, pc, 9)
        self.assertEqual((a.log, a.failed, a.rips, a.routes()), (c.log, c.failed, c.rips,
                                                                 c.routes()))
        self.assertEqual(c.warnings, [])


class Recording(unittest.TestCase):
    """max_rips in NSET (trace format 2.0, spec 18.11); a major-1 recorder refuses it."""

    def test_round_trip(self):
        import os
        import tempfile
        from gridrouter import tracefile as tf
        from gridrouter.recorder import Recorder, TracedRouter
        path = os.path.join(tempfile.mkdtemp(prefix="gridrouter_m12_"), "budget.grtrace")
        r = TracedRouter(60, 40, 0.1, max_rips=400, check=True)
        r.block_cells(1, 0, 0, r.NX - 1, r.NY - 1)
        v = [pad(r, 2, (0,), 3.0, 0.8, "V.0", 0.2, 0.2), pad(r, 2, (0,), 3.0, 3.1, "V.1", 0.2, 0.2)]
        n = [pad(r, 1, (0,), 0.8, 2.0, "N.0", 0.2, 0.2), pad(r, 1, (0,), 5.1, 2.0, "N.1", 0.2, 0.2)]
        r.set_net(1, max_rips=7)                            # before attach: written at attach
        r.snapshot()
        r.on_warning = lambda kind, payload: None
        with Recorder(path, major=2) as rec:
            rec.attach(r)
            r.set_net(2, max_rips=1, via_cost=40)
            walls_run(r, v, n, ["V", "N", "V", "N", "V"])
            r.set_net(1, max_rips=-1)
            rec.routes()
        tr = tf.read_trace(path)
        self.assertEqual(tr.errors, [])
        self.assertEqual(tf.check(tr), [])
        nsets = [(c.data.net, c.data.nflags, c.data.via_cost, c.data.max_rips)
                 for c in tr.chunks if c.tag == "NSET"]
        self.assertEqual(nsets, [(1, tf.N_MAX_RIPS, -1, 7), (2, tf.N_MAX_RIPS, 40, 1),
                                 (1, 0, -1, 0)])
        st = tf.replay(tr)
        self.assertEqual((st.net_rips, st.net_settings), ({2: 1}, {2: (False, 40)}))
        k = [i for i, c in enumerate(tr.chunks) if c.tag == "NSET"][-1]
        self.assertEqual(tf.replay(tr, upto=k - 1).net_rips, {1: 7, 2: 1})
        # the budget as the file shows it: V's route_net calls hold one RBLD in all
        net_of, rbld = {}, {}
        for c in tr.chunks:
            if c.tag == "RNB ":
                net_of[c.data.route_id] = c.data.net
            elif c.tag == "RBLD":
                rbld[net_of[c.data.route_id]] = rbld.get(net_of[c.data.route_id], 0) + 1
        self.assertEqual(rbld, {1: 2, 2: 1})
        self.assertIn("max_rips 1", tf._describe(next(c for c in tr.chunks if c.tag == "NSET"
                                                      and c.data.net == 2)))
        # the spec's example bytes (18.11)
        self.assertEqual(tf.pack("NSET", dict(net=3, nflags=tf.N_NO_VIA | tf.N_MAX_RIPS,
                                              via_cost=400, max_rips=5), 2),
                         bytes.fromhex("03000000090000009001000005000000"))

    def test_check(self):
        import os
        import tempfile
        from gridrouter import tracefile as tf
        from test_trace import sample_fields2
        f = sample_fields2()
        path = os.path.join(tempfile.mkdtemp(prefix="gridrouter_m12_"), "check.grtrace")
        w = tf.TraceWriter(path, major=2)
        w.chunk("RUN ", tf.pack("RUN ", f["RUN "], 2))
        w.chunk("NSET", tf.pack("NSET", dict(net=1, nflags=0, via_cost=-1, max_rips=3), 2))
        w.chunk("NSET", tf.pack("NSET", dict(net=1, nflags=tf.N_MAX_RIPS, via_cost=-1,
                                             max_rips=1 << 31), 2))
        w.chunk("NSET", tf.pack("NSET", dict(net=1, nflags=tf.N_MAX_RIPS, via_cost=-1,
                                             max_rips=0), 2))
        w.close()
        text = "\n".join(tf.check(tf.read_trace(path)))
        self.assertIn("max_rips 3 without nflags bit 3", text)
        self.assertIn("max_rips 2147483648 >= 2^31", text)
        self.assertEqual(text.count("max_rips"), 2)
        self.assertEqual(tf.replay(tf.read_trace(path)).net_rips, {1: 0})

    def test_refused_by_major_1(self):
        import os
        import tempfile
        from gridrouter import tracefile as tf
        from gridrouter import recorder
        from gridrouter.recorder import Recorder, TracedRouter
        d = tempfile.mkdtemp(prefix="gridrouter_m12_")
        path = os.path.join(d, "budget1.grtrace")
        r = TracedRouter(40, 30, 0.1)
        rec = Recorder(path)
        rec.attach(r)
        n0 = len(tf.read_trace(path).chunks)
        with self.assertRaises(ValueError) as cm:
            r.set_net(1, max_rips=3)
        self.assertIn("major=2", str(cm.exception))
        self.assertEqual(r.net_settings(1)["max_rips"], -1)             # nothing changed
        r.set_net(1, max_rips=-1)                       # leaves the defaults: accepted, no chunk
        rec.close()
        tr = tf.read_trace(path)
        self.assertEqual(len(tr.chunks), n0 + 1)                        # + END
        self.assertEqual(tf.check(tr), [])
        q = TracedRouter(40, 30, 0.1)
        q.set_net(3, max_rips=2)
        self.assertEqual(recorder.format_major(q), 2)
        rec = Recorder(os.path.join(d, "budget1b.grtrace"))
        with self.assertRaises(ValueError) as cm:
            rec.attach(q)
        self.assertIn("set_net", str(cm.exception))
        rec.close()


class NoChange(unittest.TestCase):
    def test_reports_do_not_touch_results(self):
        """The same board with reports read after every call gives the same state."""
        r1, v, n = walls(2)
        r2, _, _ = walls(2)
        for r in (r1, r2):
            r.on_warning = lambda kind, payload: None
        for name, net, pads in (("V", 2, v), ("N", 1, n), ("V", 2, v), ("N", 1, n)):
            a = r1.route_net(net, name, pads, False, 0)
            b = r2.route_net(net, name, pads, False, 0)
            r2.failure_reasons()
            self.assertEqual(a, b)
        self.assertEqual((r1.log, r1.failed, r1.rips, r1.routes()),
                         (r2.log, r2.failed, r2.rips, r2.routes()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
