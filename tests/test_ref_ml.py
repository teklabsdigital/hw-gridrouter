# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""The generalised oracle tests/ref_router_ml.py against the frozen oracle tests/ref_router.py.

At the defaults (2 layers, 2 levels, the same constants) ref_router_ml must be ref_router:
  1. random scenes (common.random_ops) and random searches (test_search.random_search) in
     every mode: grids, bookkeeping and via_ok after building the scene; per search the
     path, cost, new_via and expanded-state count; the search arguments ref_router_ml adds
     (level, via_level, layer_mask, ban, max_expand, no_via, via_cost), given at their
     neutral values, change nothing;
  2. rip-up: logged commits, then rebuild() of random subsets: grids and bookkeeping;
  3. whole boards routed with route_net / drop_to_plane and the route_all queue loop
     (test_ripup.route_board): after every route_net the grids, bookkeeping, log,
     ripped list, failures, rip count and routes() are identical.
So ref_router_ml is a faithful generalisation, and test_search_ml.py can use it as the
oracle of rt_search_ml at more layers and levels.

Run: python3 tests/test_ref_ml.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import unittest

from common import (SCALE, apply, bookkeeping, first_diff, grids, random_ops, random_path, ref,
                    rng_for)
import ref_router_ml as ref_ml
from test_ripup import make_board, route_board
from test_search import random_search

STATS = {}


def pair(nx, ny, strict, **kw):
    ref.configure(nx, ny, strict=strict, **kw)
    ref_ml.configure(nx, ny, strict=strict, **kw)
    return ref.Router(), ref_ml.Router()


class RefMlVsRef(unittest.TestCase):
    def test_constants(self):
        for strict in (False, True):
            ref.configure(30, 20, strict=strict)
            ref_ml.configure(30, 20, strict=strict)
            self.assertEqual(ref_ml.STEP, ref.STEP)
            self.assertEqual(ref_ml.TURN, ref.TURN)
            self.assertEqual(ref_ml.DIRS, ref.DIRS)
            self.assertEqual(ref_ml.VIA_COSTS, [[ref.VIA_COST] * 2] * 2)

    def run_searches(self, strict, n_scenes, n_search, seed0):
        n = found = 0
        for sc in range(n_scenes):
            rng = rng_for(seed0 + sc)
            nx, ny = rng.randint(25, 90), rng.randint(20, 70)
            pr, pm = pair(nx, ny, strict)
            n_nets = rng.randint(2, 8)
            ops = random_ops(rng, nx, ny, ref.DIRS, n_nets, post_snapshot=rng.random() < 0.8)
            apply(pr, ops)
            apply(pm, ops)
            where = "strict=%s scene %d" % (strict, sc)
            self.assertIsNone(first_diff(grids(pr), grids(pm), nx), where)
            self.assertEqual(bookkeeping(pr), bookkeeping(pm), where)
            for k in range(0, nx * ny, 7):
                for net in (1, 2, n_nets):
                    self.assertEqual(pr.via_ok(k, net), pm.via_ok(k, net), where)
            for q in range(n_search):
                net, src, tgt, wide, goal, mc, vg, rl = random_search(rng, nx, ny, n_nets, pr, True)
                a = pr.search(net, src, tgt, wide, goal=goal, max_cost=mc, via_goal=vg, relax=rl)
                ra = (a, pr.last_cost, pr.last_expanded)
                if q % 2:
                    b = pm.search(net, src, tgt, wide, goal=goal, max_cost=mc, via_goal=vg,
                                  relax=rl)
                else:                       # the [ml] arguments at their neutral values
                    b = pm.search(net, src, tgt, wide, goal=goal, max_cost=mc, via_goal=vg,
                                  relax=rl, level=1 if wide else 0, via_level=1, max_expand=0,
                                  no_via=False, via_cost=None, layer_mask=3, ban=())
                self.assertEqual(ra, (b, pm.last_cost, pm.last_expanded), "%s search %d" % (where, q))
                st = pm.last_status
                if a[0] is not None:
                    self.assertEqual(st, ref_ml.FOUND)
                elif mc is None:
                    self.assertEqual(st, ref_ml.EXHAUSTED)
                else:
                    self.assertIn(st, (ref_ml.EXHAUSTED, ref_ml.MAX_COST))
                n += 1
                found += a[0] is not None
            # still identical after the searches (they must not change anything)
            self.assertIsNone(first_diff(grids(pr), grids(pm), nx), where)
        STATS.setdefault("search", []).append((strict, n_scenes, n, found))

    def test_search_non_strict(self):
        self.run_searches(False, max(4, int(120 * SCALE)), 20, 1000)

    def test_search_strict(self):
        self.run_searches(True, max(4, int(120 * SCALE)), 20, 5000)

    def test_rip_sequences(self):
        """Logged commits and vias after snapshot(), then rebuild() of random subsets."""
        cases = 0
        for k in range(max(10, int(150 * SCALE))):
            rng = rng_for(46000 + k)
            strict = k % 2 == 1
            nx, ny = rng.randint(30, 90), rng.randint(25, 70)
            pr, pm = pair(nx, ny, strict)
            ops = random_ops(rng, nx, ny, ref.DIRS, 6, post_snapshot=False)
            apply(pr, ops)
            apply(pm, ops)
            names = ["A", "B", "C", "D"]
            for _ in range(rng.randint(1, 10)):
                name = rng.choice(names)
                item = (names.index(name) + 1, random_path(rng, nx, ny, ref.DIRS, rng.randint(2, 60)),
                        rng.random() < 0.4, rng.choice([0, 0, 1, 3]))
                for r in (pr, pm):
                    r.log.setdefault(name, []).append(item)
                    r.commit(*item)
            self.assertIsNone(first_diff(grids(pr), grids(pm), nx), "case %d" % k)
            for _ in range(rng.randint(1, 3)):
                drop = rng.sample(names, rng.randint(0, 2))
                pr.rebuild(drop)
                pm.rebuild(drop)
                self.assertIsNone(first_diff(grids(pr), grids(pm), nx), "case %d drop %r" % (k, drop))
                self.assertEqual(bookkeeping(pr), bookkeeping(pm), "case %d" % k)
                self.assertEqual(pr.log, pm.log)
            cases += 1
        STATS["rips"] = cases

    def test_route_boards(self):
        boards = steps = rips = 0
        for k in range(max(2, int(4 * SCALE))):
            strict = k % 2 == 1
            rng = rng_for(40000 + k)
            nx, ny = rng.randint(70, 130), rng.randint(50, 90)
            pads, blocks = make_board(40000 + k, strict, nx, ny, rng.randint(6, 14))
            pr, pm = pair(nx, ny, strict, max_rips=25)
            trace = []

            def rec(step, name, ripped, r):
                trace.append((step, name, list(ripped), grids(r), bookkeeping(r), list(r.log),
                              list(r.failed), r.rips, r.routes(), dict(r.width)))
            route_board(pr, nx, pads, blocks, lambda *a: rec(*a, pr))
            ref_trace, trace = trace, []
            route_board(pm, nx, pads, blocks, lambda *a: rec(*a, pm))
            self.assertEqual(len(ref_trace), len(trace))
            for a, b in zip(ref_trace, trace):
                self.assertEqual(a[:3], b[:3], "board %d step %d" % (k, a[0]))
                self.assertIsNone(first_diff(a[3], b[3], nx), "board %d step %d" % (k, a[0]))
                self.assertEqual(a[4:], b[4:], "board %d step %d" % (k, a[0]))
            boards += 1
            steps += len(trace)
            rips += pm.rips
        STATS["boards"] = (boards, steps, rips)
        self.assertGreater(rips, 0, "no rip-up happened")


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    for strict, scenes, n, found in STATS.get("search", []):
        print("ref_router_ml vs ref_router %-10s %d scenes, %d searches (%d found a path), all "
              "identical" % ("strict" if strict else "non-strict", scenes, n, found))
    if "rips" in STATS:
        print("rip sequences: %d cases, grids and bookkeeping identical" % STATS["rips"])
    if "boards" in STATS:
        print("route_board: %d boards, %d route_net calls, %d rip-ups, all identical" % STATS["boards"])
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
