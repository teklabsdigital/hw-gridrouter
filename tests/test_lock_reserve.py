# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Locked nets (lock / unlock, RQ-6) and reservations (reserve / release, RQ-2.3).

1. The route_all loop with nets locked and unlocked between route_net calls, at 2 and 4
   layers, against tests/ref_router_ml.py (its pins): after every step the live grids, the
   permanent grids (hardT / hardW / hard_novia: base folded with the locked nets), the
   bookkeeping, log, failed, rips and ripped lists are identical; no locked net is ever
   ripped; rebuild of every name at the end skips the locked ones.
2. Unlock gives exactly the router that never locked: two C routers run the same random
   operations (commits, vias, rips, claim_disc of a locked net, and permanent claims made
   while locked: claim_rect, block_rect, add_pad, block_cells), one of them with locks;
   after the unlocks every grid, the ownership (owners, owned_count) and the bookkeeping
   are the same, and they stay the same through later rips and routing.  The base grids
   are freed when nothing is locked.
3. Refusals: rip (and rt_rip itself), commit, add_via, route_net and drop_to_plane on a
   locked net raise; argument checks; lock before snapshot() only records.
4. Victims: a net that can reach its pad only by ripping a locked net fails (no_path,
   naming the locked net) and rips nothing; unlocked, the same net rips it.
5. snapshot() makes a locked net permanent and clears locked; the direct-write warning
   fires for a direct write onto a locked net's cell and not for one elsewhere.

Reservations:
6. The route_all loop with reservations made, released (release, release_net) and used, and
   nets locked and unlocked, at 2 and 4 layers and with net classes, against
   tests/ref_router_ml.py ([res]): after every step the reservations and their states, the
   live and permanent grids, the bookkeeping, log, failed and rips are identical.
7. release gives exactly the router that never reserved: fixed copper, a plane-drop via, a
   permanent claim and another net's commits over the reserved cells, a direct write to a cell
   elsewhere, snapshot() and a claim after it (legacy and class mode, before and after the
   snapshot); and the unlock random cases again with reservations made, used, restored and
   released, fixed copper, block_vias and a second snapshot between the operations.
8. Behaviour: the snapshot warning for a direct write to a reserved cell; once used, a reserved
   cell the net did not take is free to another net's normal search; release after use keeps
   val consistent with the ownership lists; locks over a reservation; a relaxed search never
   crosses a used reservation's copper (no rip); rip restores; block_vias in both modes;
   arguments and the area form; a reservation cuts no plane.
9. Recording: a round trip (check clean, replay's reservations equal Router.reservations at
   every chunk boundary that matters) and the refusals of a major-1 recorder.

Run: python3 tests/test_lock_reserve.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import unittest

from common import BLOCK, SCALE, first_diff_ml, grids_ml, gridrouter, random_path, rng_for
import ref_router_ml as ref_ml
from test_layers import bookkeeping_ml, make_board_ml, random_layers
from test_ripup import make_board, setup_board

STATS = {}


def hard_ml(r):
    """The permanent grids, level by level, layer by layer, then hard_novia: a C router or a
    ref_router_ml oracle (hard_grid / hard_novia)."""
    if hasattr(r, "hard_grid"):
        return [list(x) for lev in range(ref_ml.NLEV) for x in r.hard_grid(lev)] + \
            [list(r.hard_novia())]
    return [list(x) for lev in r._hard for x in lev] + [list(r.hard_novia)]


def locked_of(r):
    return tuple(sorted(r.pinned)) if hasattr(r, "pinned") else r.locked


# -- 1. against the oracle -------------------------------------------------------------------
def route_with_locks(r, nx, pads, blocks, seed, check, max_steps=200):
    """test_ripup.route_board's loop, with a lock or an unlock drawn before some steps (the
    same draws for both routers while their states agree): mostly a routed net, sometimes
    one still queued (locked with no copper since the snapshot).  A queued name of a locked
    net is skipped (route_net would refuse it)."""
    pads_of, power_of, net_of = setup_board(r, nx, pads, blocks)
    rng = rng_for(seed)
    queue = sorted(pads_of, key=lambda n: -len(pads_of[n]))
    steps = 0
    while queue and steps < max_steps:
        steps += 1
        x = rng.random()
        locked = set(locked_of(r))
        if x < 0.3 and r.log:
            name = sorted(r.log)[rng.randrange(len(r.log))]
            r.lock(net_of[name])
        elif x < 0.34 and len(queue) > 1:
            r.lock(net_of[queue[-1]])
        elif x < 0.42 and locked:
            r.unlock(sorted(locked)[rng.randrange(len(locked))])
        name = queue.pop(0)
        if net_of[name] in locked_of(r):
            check(steps, name, None)
            continue
        wide = power_of[name] == 3
        ripped = r.route_net(net_of[name], name, pads_of[name], wide, power_of[name])
        for v in ripped:
            if v not in queue:
                queue.append(v)
        check(steps, name, ripped)
    return net_of


class VsOracle(unittest.TestCase):
    def run_layers(self, nl, n_boards, seed0):
        st = STATS.setdefault(nl, dict(boards=0, steps=0, locks=0, locked_steps=0, rips=0,
                                       skipped=0, held=0))
        for k in range(n_boards):
            rng = rng_for(seed0 + k)
            strict = rng.random() < 0.3
            nx, ny = rng.randint(70, 110), rng.randint(50, 80)
            if nl == 2:
                c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25)
                ref_ml.configure(nx, ny, strict=strict, max_rips=25)
                pads, blocks = make_board(seed0 + k, strict, nx, ny, rng.randint(8, 14))
            else:
                layers, cost = random_layers(rng, nl)
                c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, layers=layers,
                                      layer_cost=cost)
                ref_ml.configure(nx, ny, strict=strict, max_rips=25, nl=nl, step=c.STEP,
                                 layer_cost=c.layer_cost, mode=c.layer_modes)
                routable = [l for l in range(nl) if c.layer_modes[l] != "none"]
                pads, blocks = make_board_ml(seed0 + k, strict, nx, ny, rng.randint(8, 14), nl,
                                             routable)
            c.on_warning = lambda kind, payload: None     # the rip budget may run out
            p = ref_ml.Router()
            where = "nl=%d board %d" % (nl, k)
            states = []
            for r in (p, c):
                trace = []

                def chk(step, name, ripped, r=r, trace=trace):
                    trace.append((step, name, ripped, locked_of(r), grids_ml(r), hard_ml(r),
                                  bookkeeping_ml(r), {n: list(v) for n, v in r.log.items()},
                                  list(r.failed), r.rips))
                net_of = route_with_locks(r, nx, pads, blocks, seed0 + k + 500, chk)
                # rebuild every name: the locked ones are skipped and keep their copper
                locked = locked_of(r)
                names = sorted(r.log)
                skipped = [n for n in names if net_of[n] in locked]
                if r is c:
                    self.assertEqual(r.rebuild(names), skipped, where)
                else:
                    r.rebuild(names)
                self.assertEqual(sorted(r.log), skipped, where)
                trace.append(("rebuild", None, None, locked, grids_ml(r), hard_ml(r),
                              bookkeeping_ml(r), sorted(r.log), list(r.failed), r.rips))
                for net in locked:
                    r.unlock(net)
                trace.append(("unlock", None, None, locked_of(r), grids_ml(r), hard_ml(r),
                              bookkeeping_ml(r), sorted(r.log), list(r.failed), r.rips))
                states.append((trace, net_of, skipped))
            self.assertEqual(len(states[0][0]), len(states[1][0]), where)
            for a, b in zip(states[0][0], states[1][0]):
                if a != b:
                    d = first_diff_ml(a[4], b[4], nx, nl) or first_diff_ml(a[5], b[5], nx, nl)
                    self.fail("%s step %r: %s" % (where, a[0], d or "bookkeeping differs"))
            # no locked net was ever ripped
            trace, net_of, skipped = states[1]
            for step in trace:
                if step[2]:
                    self.assertFalse({net_of[n] for n in step[2]} & set(step[3]), where)
            self.assertFalse(c._L.rt_has_base(c._r), where)    # nothing pinned: base freed
            st["boards"] += 1
            st["steps"] += len(trace) - 2
            st["locked_steps"] += sum(1 for s in trace[:-2] if s[3])
            st["skipped"] += len(skipped)
            st["rips"] += c.rips
            st["held"] += sum(1 for s in trace[:-2] if s[2] is None)

    def test_2_layers(self):
        self.run_layers(2, max(3, int(10 * SCALE)), 91000)

    def test_4_layers(self):
        self.run_layers(4, max(3, int(8 * SCALE)), 92000)


# -- 2. unlock = never locked ----------------------------------------------------------------
def state(r):
    """Everything a later call can see: grids, permanent grids, ownership, bookkeeping."""
    nets = range(1, 10)
    cells = [(l, i) for l in range(r.NL) for i in range(0, r.NC, 7)]
    return (grids_ml(r), hard_ml(r), [r.owned_count(n) for n in nets],
            [sorted(r.owners(lev, cells)) for lev in (0, 1)], bookkeeping_ml(r),
            {n: list(v) for n, v in r.log.items()})


def unlock_case(seed, nl, res=False):
    """(problem or None, counts) for one random case.  res: r1 also reserves (cells and areas,
    used, restored and released on the way), and both routers get fixed copper, block_vias
    and sometimes a second snapshot() between the operations."""
    rng = rng_for(seed)
    nx, ny = rng.randint(40, 90), rng.randint(30, 70)
    strict = rng.random() < 0.4
    dirs = gridrouter.make_dirs(strict)
    kw = dict(strict=strict) if nl == 2 else dict(strict=strict, layers=[{}] * nl)
    r1, r2 = (gridrouter.Router(nx, ny, 0.1, **kw) for _ in range(2))
    W, H = (nx - 1) * 0.1, (ny - 1) * 0.1

    def pad_args():
        hw, hh = rng.uniform(0.1, 0.5), rng.uniform(0.1, 0.5)
        cx, cy = rng.uniform(hw + 0.05, W - hw - 0.05), rng.uniform(hh + 0.05, H - hh - 0.05)
        return (rng.randint(1, 9), (rng.randrange(nl),), cx, cy, cx - hw, cy - hh, cx + hw,
                cy + hh, rng.choice([0, 1]))

    def path():
        p = random_path(rng, nx, ny, dirs, rng.randint(2, 50))
        return [(l if l == 0 else nl - 1, i) for l, i in p]     # layer 1 is the bottom layer

    pre = [("add_pad", pad_args()) for _ in range(rng.randint(2, 8))]
    pre.append(("commit", (rng.randint(1, 9), path(), rng.random() < 0.3, 0, False)))
    for name, args in pre:
        for r in (r1, r2):
            getattr(r, name)(*args)
    for r in (r1, r2):
        r.snapshot()
    nets = list(range(1, 10))
    for _ in range(rng.randint(2, 8)):          # copper owned since the snapshot
        net = rng.choice(nets)
        c = (net, path(), rng.random() < 0.3, rng.choice([0, 1]), rng.random() < 0.3)
        for r in (r1, r2):
            r.log.setdefault("N%d" % net, []).append(c[:4])
            r.commit(*c)
    lockset = rng.sample(nets, rng.randint(1, 3))
    for net in lockset:
        r1.lock(net)
    counts = dict(perm=0, ops=0, res=0, used=0, restored=0, extra=0)
    if res:
        for r in (r1, r2):
            r.on_warning = lambda kind, payload: None
        for _ in range(rng.randint(1, 3)):
            reserve_random(r1, rng, nets, path, nl, W, H)
            counts["res"] += 1
    for _ in range(rng.randint(4, 14)):        # the same operations on both routers
        free = [n for n in nets if n not in lockset]
        if res and rng.random() < 0.35:
            op = extra_op(rng, r1, free, nl, W, H, nets, path)
            counts["extra"] += 1
            if op[0] == "r1":
                op[1](rng)
                continue
            before = r1.reservations
            for r in (r1, r2):
                getattr(r, op[0])(*op[1])
            note_states(before, r1.reservations, counts)
            continue
        x = rng.random()
        if x < 0.25:
            op = ("commit", (rng.choice(free), path(), rng.random() < 0.3, 0, rng.random() < 0.2))
        elif x < 0.35:
            op = ("add_via", (rng.choice(free), rng.randrange(nx), rng.randrange(ny), 0))
        elif x < 0.45:
            op = ("rip", (rng.choice(free),))
        elif x < 0.52:
            op = ("rebuild", (["N%d" % rng.choice(free)],))
        elif x < 0.6:                           # a claim of a locked net after the snapshot
            op = ("claim_disc", (rng.choice(lockset), rng.randrange(nl), rng.randrange(nx),
                                 rng.randrange(ny), 2, 3))
        elif x < 0.7:
            op = ("add_pad", pad_args())
        elif x < 0.8:
            x0, y0 = rng.uniform(0, W), rng.uniform(0, H)
            op = ("block_rect", (x0, y0, x0 + rng.uniform(0.1, 1.0), y0 + rng.uniform(0.1, 1.0)))
        elif x < 0.9:
            x0, y0 = rng.uniform(0, W), rng.uniform(0, H)
            op = ("claim_rect", (rng.choice([rng.randint(1, 9), BLOCK]), (rng.randrange(nl),),
                                 x0, y0, x0 + 0.5, y0 + 0.3, 0.2, 0.4))
        else:
            i0, j0 = rng.randrange(nx), rng.randrange(ny)
            op = ("block_cells", (rng.randrange(nl), i0, j0, min(nx - 1, i0 + 6),
                                  min(ny - 1, j0 + 4)))
        counts["perm"] += op[0] in ("add_pad", "block_rect", "claim_rect", "block_cells")
        counts["ops"] += 1
        before = r1.reservations if res else None
        for r in (r1, r2):
            getattr(r, op[0])(*op[1])
        if res:
            note_states(before, r1.reservations, counts)
    if (r1.locked or r1.reservations) and not r1._L.rt_has_base(r1._r):
        return "no base grids while locked or reserved", counts
    ends = [("unlock", n) for n in lockset] + [("release", rid) for rid in r1.reservations]
    for what, x in sorted(ends, key=lambda e: rng.random()):
        getattr(r1, what)(x)
    if r1._L.rt_has_base(r1._r):
        return "base grids kept after the last unlock", counts
    if r1.locked or r1.reservations:
        return "locked or reservations not empty", counts
    if res and r1.warnings != r2.warnings:
        return "warnings differ: %r, %r" % (r1.warnings, r2.warnings), counts
    if state(r1) != state(r2) or (res and planes_of(r1) != planes_of(r2)):
        d = first_diff_ml(grids_ml(r1), grids_ml(r2), nx, nl) or \
            first_diff_ml(hard_ml(r1), hard_ml(r2), nx, nl)
        return "after unlock: %s" % (d or "ownership or bookkeeping differs"), counts
    # the ownership is intact: later rips and routing agree too
    for net in lockset:
        for r in (r1, r2):
            r.rip(net)
    c = (rng.choice(nets), path(), False, 0)
    for r in (r1, r2):
        r.commit(*c)
    if state(r1) != state(r2):
        return "after the rips that follow", counts
    return None, counts


def reserve_random(r, rng, nets, path, nl, W, H):
    """A random reservation on r: a path's cells (wide, power, anchors drawn) or an area."""
    net = rng.choice(nets)
    if rng.random() < 0.7:
        p = path()
        y = rng.random()
        an = None if y < 0.5 else [] if y < 0.65 else [rng.choice(p)] if y < 0.9 else p[:3]
        return r.reserve(net, cells=p, wide=rng.random() < 0.3, power=rng.choice([0, 0, 1]),
                         anchors=an)
    x0, y0 = rng.uniform(0, W), rng.uniform(0, H)
    lay = tuple(sorted(rng.sample(range(nl), rng.randint(1, nl))))
    return r.reserve(net, area=(x0, y0, x0 + rng.uniform(0.1, 1.5), y0 + rng.uniform(0.1, 1.0)),
                     layers=lay)


def extra_op(rng, r1, free, nl, W, H, nets, path):
    """An operation of the reservation cases: (name, args) for both routers, or ("r1", fn)."""
    y = rng.random()
    x0, y0 = rng.uniform(0.2, W - 0.2), rng.uniform(0.2, H - 0.2)
    if y < 0.2:
        return ("add_fixed_segment", (rng.choice(free), rng.randrange(nl), x0, y0,
                                      min(W, max(0.0, x0 + rng.uniform(-1, 1) + 0.05)),
                                      min(H, max(0.0, y0 + rng.uniform(-1, 1))),
                                      rng.choice([0.15, 0.2, 0.3])))
    if y < 0.32:
        return ("add_fixed_via", (rng.choice(free), x0, y0, 0.6, 0.3))
    if y < 0.55:
        return ("block_vias", (x0, y0, x0 + rng.uniform(0.0, 0.8), y0 + rng.uniform(0.0, 0.8),
                               rng.choice([None] + free)))
    if y < 0.62:
        return ("snapshot", ())
    live = sorted(rid for rid, (n, _) in r1.reservations.items() if n in free)
    if live and y < 0.72:                       # a commit through a reservation: uses it
        x = r1.reservation(rng.choice(live))
        if x.state == "used":
            return ("rip", (x.net,))            # restores it
        if x.kind == "cells":
            return ("commit", (x.net, x.cells, False, 0))
    if y < 0.82:
        return ("r1", lambda rng: reserve_random(r1, rng, nets, path, nl, W, H))
    live = sorted(r1.reservations)
    if live and y < 0.92:
        return ("r1", lambda rng: r1.release(rng.choice(live)))
    net = rng.choice(nets)
    return ("r1", lambda rng: r1.release_net(net))


def note_states(before, after, counts):
    for rid, (_, st) in after.items():
        old = before.get(rid, (None, None))[1]
        counts["used"] += st == "used" and old == "active"
        counts["restored"] += st == "active" and old == "used"


def planes_of(r):
    return [list(p) for p in r.novia_planes], [list(p) for p in r.hard_novia_planes]


class UnlockIdentity(unittest.TestCase):
    def test_random_with_reservations(self):
        n = max(10, int(200 * SCALE))
        tot = {}
        for nl in (2, 4):
            for k in range(n):
                err, counts = unlock_case(95000 + k + 10000 * nl, nl, res=True)
                self.assertIsNone(err, "nl=%d case %d: %s" % (nl, k, err))
                for key, v in counts.items():
                    tot[key] = tot.get(key, 0) + v
        tot["cases"] = 2 * n
        STATS["unlock_res"] = tot

    def test_random(self):
        n = max(10, int(200 * SCALE))
        perm = ops = 0
        for nl in (2, 4):
            for k in range(n):
                err, counts = unlock_case(93000 + k + 10000 * nl, nl)
                self.assertIsNone(err, "nl=%d case %d: %s" % (nl, k, err))
                perm += counts["perm"]
                ops += counts["ops"]
        STATS["unlock"] = (2 * n, ops, perm)

    def test_lock_unlock_twice(self):
        """Lock, unlock, lock again: the same values each time."""
        r = gridrouter.Router(50, 40, 0.1)
        r.snapshot()
        r.commit(3, [(0, 10 * 50 + 5), (0, 10 * 50 + 6), (1, 10 * 50 + 6), (1, 11 * 50 + 6)],
                 False, 0)
        s0 = state(r)
        r.lock(3)
        s1 = state(r)
        self.assertNotEqual(hard_ml(r), s0[1])
        r.unlock(3)
        self.assertEqual(state(r), s0)
        r.lock(3)
        r.lock(3)                               # again: nothing changes
        self.assertEqual(state(r), s1)
        r.unlock(3)
        r.unlock(3)
        self.assertEqual(state(r), s0)


# -- 3. refusals -----------------------------------------------------------------------------
class Refusals(unittest.TestCase):
    def test_calls_on_a_locked_net(self):
        nx = 60
        r = gridrouter.Router(nx, 40, 0.1, edge_margin=None)
        r.add_pad(1, (0,), 1.0, 1.0, 0.95, 0.95, 1.05, 1.05, 0)
        r.add_pad(1, (0,), 4.0, 1.0, 3.95, 0.95, 4.05, 1.05, 0)
        r.snapshot()
        pads = [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
                (4.0, 1.0, (0,), [(0, 10 * nx + 40)], "A.1")]
        self.assertEqual(r.route_net(1, "A", pads, False, 0), [])
        before = state(r)
        r.lock(1)
        locked = state(r)
        self.assertEqual(r.locked, (1,))
        self.assertEqual(r._L.rt_pinned(r._r, 1), 1)
        calls = (("rip", lambda: r.rip(1)),
                 ("commit", lambda: r.commit(1, [(0, 20 * nx + 5), (0, 20 * nx + 6)], False, 0)),
                 ("add_via", lambda: r.add_via(1, 30, 30, 0)),
                 ("route_net", lambda: r.route_net(1, "A", pads, False, 0)),
                 ("drop_to_plane", lambda: r.drop_to_plane(1, "A", pads[0], set())))
        for what, call in calls:
            with self.assertRaises(gridrouter.RouterError) as cm:
                call()
            self.assertIn("locked", str(cm.exception), what)
            self.assertIn(what, str(cm.exception))
        self.assertEqual(state(r), locked)      # nothing changed
        self.assertEqual(r._L.rt_rip(r._r, 1), -4)          # the C core refuses too
        self.assertEqual(state(r), locked)
        self.assertEqual(r.rebuild(["A", "nothing", "A"]), ["A", "A"])
        self.assertEqual(list(r.log), ["A"])
        self.assertEqual(state(r), locked)
        r.unlock(1)
        self.assertEqual(state(r), before)
        self.assertEqual(r.rebuild(["A"]), [])
        self.assertEqual(r.edges.get(1), None)

    def test_arguments(self):
        r = gridrouter.Router(30, 20, 0.1)
        for bad in (0, -1, BLOCK, True, 1.0, "3", None):
            with self.assertRaises(ValueError):
                r.lock(bad)
            with self.assertRaises(ValueError):
                r.unlock(bad)
        r.lock(BLOCK - 1)
        r.unlock(5)                             # not locked: nothing to do
        self.assertEqual(r.locked, (BLOCK - 1,))
        self.assertEqual(gridrouter._ERRORS[r._L.rt_pin(r._r, 0)], "bad argument")

    def test_before_snapshot(self):
        """Before snapshot() lock only records (the C core pins nothing) and the calls are
        refused; snapshot() ends the lock."""
        r = gridrouter.Router(40, 30, 0.1)
        r.commit(2, [(0, 5 * 40 + 5), (0, 5 * 40 + 6)], False, 0)
        g0 = (grids_ml(r), hard_ml(r))
        r.lock(4)
        r.lock(2)
        self.assertEqual(r.locked, (2, 4))
        self.assertEqual((r._L.rt_pinned(r._r, 2), r._L.rt_has_base(r._r)), (0, 0))
        self.assertEqual(r._L.rt_pin(r._r, 2), -4)          # the C core: not before a snapshot
        self.assertEqual((grids_ml(r), hard_ml(r)), g0)
        with self.assertRaises(gridrouter.RouterError):
            r.commit(2, [(0, 6 * 40 + 5)], False, 0)
        with self.assertRaises(gridrouter.RouterError):
            r.rip(2)
        r.unlock(4)
        r.snapshot()
        self.assertEqual(r.locked, ())
        r.commit(2, [(0, 7 * 40 + 5), (0, 7 * 40 + 6)], False, 0)     # allowed again


# -- 4. victims --------------------------------------------------------------------------------
def wall_board(lock):
    """Net 1 (A) runs across the whole width on F.Cu; B.Cu is blocked, so no via fits.  Net 2
    (B) has a pad on each side of A's track."""
    nx, ny = 60, 40
    r = gridrouter.Router(nx, ny, 0.1, edge_margin=None, strict=True)
    r.block_cells(1, 0, 0, nx - 1, ny - 1)
    spots = {"A": (1, ((0.1, 2.0), (5.8, 2.0))), "B": (2, ((3.0, 0.5), (3.0, 3.5)))}
    pads = {}
    for name, (net, xy) in spots.items():
        pads[name] = []
        for k, (cx, cy) in enumerate(xy):
            r.add_pad(net, (0,), cx, cy, cx - 0.05, cy - 0.05, cx + 0.05, cy + 0.05, 0)
            cell = int(round(cy / 0.1)) * nx + int(round(cx / 0.1))
            pads[name].append((cx, cy, (0,), [(0, cell)], "%s.%d" % (name, k)))
    r.snapshot()
    r.on_warning = lambda kind, payload: None
    assert r.route_net(1, "A", pads["A"], False, 0) == [] and not r.failed
    if lock:
        r.lock(1)
    return r, pads


class Victims(unittest.TestCase):
    def test_locked_net_is_never_ripped(self):
        r, pads = wall_board(False)             # control: B rips A
        self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), ["A"])
        self.assertEqual(r.failed, [])
        r, pads = wall_board(True)
        a = (dict(r.edges[1]), r.owned_count(1), grids_ml(r))
        self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), [])
        self.assertEqual(r.failed, [("B", "B.1")])
        reason, detail = r.failures[("B", "B.1")]
        self.assertEqual(reason, "no_path")
        self.assertIn("locked nets are never crossed: net 1", detail)
        self.assertEqual(r.rips, 0)             # no relaxed search found a path
        self.assertEqual((dict(r.edges[1]), r.owned_count(1)), a[:2])
        # a target on the locked net's copper names it
        nx = r.NX
        held = (3.0, 2.0, (0,), [(0, 20 * nx + 30)], "B.x")
        r.route_net(2, "B", [pads["B"][0], held], False, 0)
        reason, detail = r.failures[("B", "B.x")]
        self.assertEqual(reason, "target_blocked")
        self.assertIn("net 1 (locked)", detail)
        r.unlock(1)                             # and unlocked it is a victim again
        self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), ["A"])


# -- 5. snapshot ---------------------------------------------------------------------------------
class Snapshot(unittest.TestCase):
    def make(self):
        nx = 50
        r = gridrouter.Router(nx, 40, 0.1)
        r.snapshot()
        r.commit(3, [(0, 10 * nx + 8), (0, 10 * nx + 9), (1, 10 * nx + 9), (1, 11 * nx + 9)],
                 True, 0)
        r.commit(4, [(0, 30 * nx + 8), (0, 30 * nx + 9)], False, 0)
        r.log = {"C": [(3, None, True, 0)], "D": [(4, None, False, 0)]}
        got = []
        r.on_warning = lambda kind, payload: got.append((kind, payload))
        return r, got

    def test_locked_net_becomes_permanent(self):
        r, got = self.make()
        q, _ = self.make()
        r.lock(3)
        r.snapshot()
        q.snapshot()
        self.assertEqual(r.locked, ())
        self.assertEqual((r._L.rt_has_base(r._r), r._L.rt_pinned(r._r, 3)), (0, 0))
        self.assertEqual(state(r), state(q))    # the same as a snapshot without the lock
        self.assertEqual(got, [])
        edges = dict(r.edges[3])
        r.rip(3)                                # permanent now: nothing to remove
        self.assertEqual((dict(r.edges[3]), r.owned_count(3)), (edges, 0))
        self.assertEqual(state(r), state(q))
        r.lock(3)                               # a lock after the snapshot holds no claims
        self.assertEqual(state(r), state(q))

    def test_direct_write_warning(self):
        nx = 50
        idx = 10 * nx + 9                       # a cell net 3 owns on level 0, layer 0
        for where, write in (("val", lambda r: r.T[0].__setitem__(idx, BLOCK)),
                             ("hard", lambda r: r.hardT[0].__setitem__(idx, 0)),
                             ("novia", lambda r: r.novia.__setitem__(idx, 0))):
            r, got = self.make()
            self.assertEqual(r.T[0][idx], 3)
            r.lock(3)
            write(r)
            r.snapshot()
            self.assertEqual(len(got), 1, where)
            kind, payload = got[0]
            self.assertEqual((kind, payload["nets"]), ("direct_write", [3]), where)
            self.assertGreaterEqual(payload["cells"], 1, where)
            self.assertEqual(r.warnings, got, where)
            self.assertEqual(r.T[0][idx], 3, where)         # the claims' value is kept
        # a direct write elsewhere, on a cell net 4 owns (not locked), or a free cell: none
        r, got = self.make()
        r.lock(3)
        r.T[0][30 * nx + 9] = BLOCK
        r.T[1][35 * nx + 30] = 7
        r.snapshot()
        self.assertEqual(got, [])
        self.assertEqual((r.T[0][30 * nx + 9], r.hardT[1][35 * nx + 30]), (BLOCK, 7))
        # the default on_warning: a GridrouterWarning
        import warnings
        r, _ = self.make()
        del r.on_warning
        r.lock(3)
        r.T[0][idx] = 0
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            r.snapshot()
        self.assertEqual([x.category for x in w], [gridrouter.GridrouterWarning])
        self.assertIn("locked nets 3", str(w[0].message))


# == reservations ===============================================================================
def res_of(r):
    """{rid: (net, state)}: Router.reservations, or the oracle's reservations()."""
    x = r.reservations
    return x() if callable(x) else x


def release_net(r, net):
    if not hasattr(r, "res"):
        return r.release_net(net)
    rids = [rid for rid, (n, _) in res_of(r).items() if n == net]
    for rid in rids:
        r.release(rid)
    return rids


def lane_cells(nx, a, b):
    """(layer, idx) cells of an L-shaped lane on cell a's layer, from a to b's (i, j)."""
    layer, ia = a
    i0, j0, i1, j1 = ia % nx, ia // nx, b[1] % nx, b[1] // nx
    out = []
    st = 1 if i1 >= i0 else -1
    for i in range(i0, i1 + st, st):
        out.append((layer, j0 * nx + i))
    st = 1 if j1 >= j0 else -1
    for j in range(j0 + st, j1 + st, st):
        out.append((layer, j * nx + i1))
    return out


def all_grids(r):
    """Every value grid, then every no-via plane (the oracle: planes; C: novia_planes)."""
    g = r.grid if hasattr(r, "grid") else r._grid
    pl = r.planes if hasattr(r, "res") else r.novia_planes
    return [list(x) for lev in g for x in lev] + [list(p) for p in pl]


# -- 6. against the oracle -----------------------------------------------------------------------
def route_with_res(r, nx, pads, blocks, seed, check, cls_of=None, max_steps=200):
    """route_with_locks's loop with reservations: before some steps a lane is reserved for a
    net (queued or routed) between two of its pads, a reservation is released, or all of a
    net's; a lock or an unlock is drawn too.  The same draws for both routers while their
    states agree."""
    for net, (k, fb) in sorted((cls_of or {}).items()):
        r.set_net(net, cls=k, allow_fallback=fb)
    pads_of, power_of, net_of = setup_board(r, nx, pads, blocks)
    rng = rng_for(seed)
    queue = sorted(pads_of, key=lambda n: -len(pads_of[n]))
    steps = 0
    while queue and steps < max_steps:
        steps += 1
        x = rng.random()
        live = res_of(r)
        locked = set(locked_of(r))
        if x < 0.3:
            names = sorted(set(queue) | set(r.log))
            name = queue[0] if rng.random() < 0.8 else names[rng.randrange(len(names))]
            ps = [p for p in pads_of[name] if p[3]]
            path = None
            if len(ps) >= 2 and rng.random() < 0.8:
                # the path route_net's first search would take now: reserved, it is usually
                # taken again (then the reservation is used)
                p0 = pads_of[name][0]
                p1 = min(pads_of[name][1:], key=lambda p: abs(p[0] - p0[0]) + abs(p[1] - p0[1]))
                kw = {}
                if cls_of is not None and hasattr(r, "res"):    # the oracle: the class's levels
                    c = ref_ml.CLASSES.cls[r.class_of(net_of[name])]
                    kw = dict(level=c["level"], via_level=c["via_level"], via_plane=c["plane"])
                if p0[3] and p1[3]:
                    path, _ = r.search(net_of[name], set(p0[3]), set(p1[3]), power_of[name] == 3,
                                       goal=(int(round(p1[0] / 0.1)), int(round(p1[1] / 0.1))),
                                       **kw)
            if path:
                r.reserve(net_of[name], cells=list(path), wide=power_of[name] == 3,
                          power=power_of[name])
            elif len(pads_of[name]) >= 2:
                ps = [p if p[3] else p[:3] + [[(p[2][0], int(round(p[1] / 0.1)) * nx +
                                                int(round(p[0] / 0.1)))]] for p in pads_of[name]]
                a, b = ps[0][3][0], ps[1][3][rng.randrange(len(ps[1][3]))]
                cells = lane_cells(nx, a, b)
                y = rng.random()
                an = None if y < 0.35 else [cells[len(cells) // 2]] if y < 0.6 else \
                    [] if y < 0.7 else [a] if y < 0.9 else [a, cells[-1]]
                r.reserve(net_of[name], cells=cells, wide=power_of[name] == 3,
                          power=power_of[name] if rng.random() < 0.5 else 0, anchors=an)
        elif x < 0.4 and live:
            r.release(sorted(live)[rng.randrange(len(live))])
        elif x < 0.44 and live:
            release_net(r, live[sorted(live)[rng.randrange(len(live))]][0])
        elif x < 0.56 and r.log:
            name = sorted(r.log)[rng.randrange(len(r.log))]
            r.lock(net_of[name])
        elif x < 0.64 and locked:
            r.unlock(sorted(locked)[rng.randrange(len(locked))])
        elif x < 0.8:                           # rip a net whose reservation is used: restored
            nets = {n for n, sv in live.values() if sv == "used"} - locked
            names = sorted(nm for nm in r.log if net_of[nm] in nets)
            if names:
                nm = names[rng.randrange(len(names))]
                r.rebuild([nm])
                if nm not in queue:
                    queue.append(nm)
        name = queue.pop(0)
        if net_of[name] in locked_of(r):
            check(steps, name, None)
            continue
        wide = power_of[name] == 3
        ripped = r.route_net(net_of[name], name, pads_of[name], wide, power_of[name])
        for v in ripped:
            if v not in queue:
                queue.append(v)
        check(steps, name, ripped)
    return net_of


class ResVsOracle(unittest.TestCase):
    def run_boards(self, nl, n_boards, seed0, classes=False):
        from test_classes import assign, random_classes
        key = "res %d%s" % (nl, " classes" if classes else "")
        st = STATS.setdefault(key, dict(boards=0, steps=0, reserved=0, used=0, restored=0,
                                        rips=0, failed=0))
        for k in range(n_boards):
            rng = rng_for(seed0 + k)
            strict = rng.random() < 0.3
            nx, ny = rng.randint(70, 110), rng.randint(50, 80)
            kw, ckw = {}, {}
            if classes:
                cl, rules, es, merge = random_classes(rng)
                kw = dict(classes=cl, rules=rules, edge_safe=es, merge_levels=merge)
            if nl != 2:
                layers, cost = random_layers(rng, nl)
                kw.update(layers=layers, layer_cost=cost)
            c = gridrouter.Router(nx, ny, 0.1, strict=strict, max_rips=25, **kw)
            if classes:
                ckw = dict(classes=c._ct)
            if nl == 2 and not classes:
                ref_ml.configure(nx, ny, strict=strict, max_rips=25)
                pads, blocks = make_board(seed0 + k, strict, nx, ny, rng.randint(8, 14))
            else:
                ref_ml.configure(nx, ny, strict=strict, max_rips=25, nl=nl, step=c.STEP,
                                 layer_cost=c.layer_cost, mode=c.layer_modes, **ckw)
                routable = [l for l in range(nl) if c.layer_modes[l] != "none"]
                pads, blocks = make_board_ml(seed0 + k, strict, nx, ny,
                                             rng.randint(4, 8) if classes else rng.randint(6, 12),
                                             nl, routable)
            cls_of = assign(rng, pads, kw["classes"]) if classes else None
            c.on_warning = lambda kind, payload: None
            p = ref_ml.Router()
            where = "%s board %d" % (key, k)
            states = []
            for r in (p, c):
                trace = []

                def chk(step, name, ripped, r=r, trace=trace):
                    trace.append((step, name, ripped, locked_of(r), res_of(r), all_grids(r),
                                  hard_ml(r), bookkeeping_ml(r),
                                  {n: list(v) for n, v in r.log.items()}, list(r.failed), r.rips))
                route_with_res(r, nx, pads, blocks, seed0 + k + 700, chk, cls_of)
                names = sorted(r.log)
                r.rebuild(names[:3])
                trace.append(("rebuild", None, None, locked_of(r), res_of(r), all_grids(r),
                              hard_ml(r), bookkeeping_ml(r), sorted(r.log), list(r.failed),
                              r.rips))
                for net in locked_of(r):
                    r.unlock(net)
                for rid in sorted(res_of(r)):
                    r.release(rid)
                trace.append(("end", None, None, locked_of(r), res_of(r), all_grids(r),
                              hard_ml(r), bookkeeping_ml(r), sorted(r.log), list(r.failed),
                              r.rips))
                states.append(trace)
            self.assertEqual(len(states[0]), len(states[1]), where)
            for a, b in zip(states[0], states[1]):
                if a != b:
                    d = first_diff_ml(a[5], b[5], nx, nl) or first_diff_ml(a[6], b[6], nx, nl)
                    diffs = [i for i in range(len(a)) if a[i] != b[i]]
                    self.fail("%s step %r: %s (fields %s)" % (where, a[0], d, diffs))
            self.assertFalse(c._L.rt_has_base(c._r), where)
            trace = states[1]
            seen = {}
            for step in trace:
                for rid, (_, sv) in step[4].items():
                    old = seen.get(rid)
                    st["used"] += sv == "used" and old != "used"
                    st["restored"] += sv == "active" and old == "used"
                    seen[rid] = sv
            st["reserved"] += len(seen)
            st["boards"] += 1
            st["steps"] += len(trace) - 2
            st["rips"] += c.rips
            st["failed"] += len(c.failed)

    def test_2_layers(self):
        self.run_boards(2, max(3, int(7 * SCALE)), 96000)

    def test_4_layers(self):
        self.run_boards(4, max(3, int(5 * SCALE)), 97000)

    def test_classes(self):
        self.run_boards(2, max(3, int(6 * SCALE)), 98000, classes=True)
        self.run_boards(4, max(3, int(4 * SCALE)), 98500, classes=True)


# -- 7. release = never reserved ---------------------------------------------------------------
FCLASSES = {"Default": {"track": 0.2, "clearance": 0.15, "via_dia": 0.6, "drill": 0.3},
            "Power": {"track": 0.5, "clearance": 0.2, "via_dia": 0.8, "drill": 0.4}}
FRULES = {"hole_clearance": 0.25, "hole_to_hole": 0.25, "edge_clearance": None}


def full_state(r):
    return state(r) + planes_of(r)


def pair(mode="legacy", nl=2, nx=60, ny=40, **kw):
    if nl != 2:
        kw["layers"] = [{}] * nl
    if mode == "class":
        kw.update(classes=FCLASSES, rules=FRULES)
    else:
        kw.setdefault("edge_margin", None)
    out = [gridrouter.Router(nx, ny, 0.1, **kw) for _ in range(2)]
    for r in out:
        r.on_warning = lambda kind, payload: None
    return out


class ReleaseIdentity(unittest.TestCase):
    def run_case(self, mode, nl, when):
        r, q = pair(mode, nl)
        nx = r.NX
        lane = [(0, 20 * nx + i) for i in range(10, 41)]
        both = (r, q)

        def do(name, *args, **kw):
            return [getattr(x, name)(*args, **kw) for x in both]
        rid = r.reserve(5, cells=lane, wide=True) if when == "before" else None
        do("add_fixed_segment", 7, 0, 2.0, 1.5, 2.0, 2.5, 0.2)        # across the lane
        do("add_fixed_via", 7, 3.0, 2.0, 0.6, 0.3)                    # on it
        do("commit", 8, [(0, 25 * nx + 35), (0, 24 * nx + 35), (0, 23 * nx + 35)], False, 0,
           end_via=True)                                              # a plane drop next to it
        do("block_rect", 1.4, 1.9, 1.6, 2.1)                          # a permanent claim on it
        do("commit", 6, [(0, 18 * nx + 15), (0, 19 * nx + 15), (0, 20 * nx + 15),
                         (0, 21 * nx + 15)], False, 0)                # another net across it
        for x in both:
            x.T[0][5 * nx + 50] = BLOCK                               # a direct write elsewhere
        if rid is not None:
            self.assertNotEqual(full_state(r), full_state(q))
        do("snapshot")
        if when == "after":
            rid = r.reserve(5, cells=lane, wide=True)
        g = full_state(r)
        self.assertNotEqual(g, full_state(q))
        do("commit", 9, [(0, j * nx + 25) for j in range(14, 27)], False, 0)   # after it
        do("add_via", 9, 25, 26, 0)
        do("block_vias", 3.5, 1.8, 3.8, 2.2, 9)
        self.assertEqual(r.reservations, {rid: (5, "active")})
        r.release(rid)
        self.assertEqual((r.reservations, r._L.rt_has_base(r._r)), ({}, 0))
        self.assertEqual(full_state(r), full_state(q), "%s nl=%d %s" % (mode, nl, when))
        self.assertEqual((r.warnings, q.warnings), ([], []))
        for net in (9, 6, 8):
            do("rip", net)
        self.assertEqual(full_state(r), full_state(q))

    def test_cases(self):
        for mode in ("legacy", "class"):
            for nl in (2, 4):
                for when in ("before", "after"):
                    self.run_case(mode, nl, when)


# -- 8. behaviour ----------------------------------------------------------------------------------
def lane_board(nx=60, ny=40, reserve=True, anchors=None, full=True):
    """B.Cu blocked; net 1's reserved lane across row 20 on F.Cu (full: the whole width)."""
    r = gridrouter.Router(nx, ny, 0.1, edge_margin=None, strict=True)
    r.on_warning = lambda kind, payload: None
    r.block_cells(1, 0, 0, nx - 1, ny - 1)
    r.snapshot()
    lane = [(0, 20 * nx + i) for i in range(nx if full else 10)]
    rid = r.reserve(1, cells=lane, anchors=anchors) if reserve else None
    return r, lane, rid


class Behaviour(unittest.TestCase):
    def test_direct_write_warning(self):
        nx = 50
        for where, write in (("val", lambda r, i: r.T[0].__setitem__(i, BLOCK)),
                             ("hard", lambda r, i: r.hardT[0].__setitem__(i, 0)),
                             ("W", lambda r, i: r.W[0].__setitem__(i, 0))):
            r = gridrouter.Router(nx, 40, 0.1)
            got = []
            r.on_warning = lambda kind, payload: got.append((kind, payload))
            r.snapshot()
            rid = r.reserve(3, cells=[(0, 20 * nx + i) for i in range(10, 30)])
            idx = 20 * nx + 15
            self.assertEqual(r.T[0][idx], 3)
            write(r, idx)
            r.snapshot()
            self.assertEqual(len(got), 1, where)
            kind, payload = got[0]
            self.assertEqual((kind, payload["nets"], payload["reservations"]),
                             ("direct_write", [], [rid]), where)
            self.assertIn("reservations %d" % rid, gridrouter._warning_text(kind, payload))
            self.assertEqual(r.T[0][idx], 3, where)          # the reservation's value is kept
            self.assertEqual(r.reservations, {rid: (3, "active")})
        r = gridrouter.Router(nx, 40, 0.1)                   # a write elsewhere: no warning
        got = []
        r.on_warning = lambda kind, payload: got.append((kind, payload))
        r.snapshot()
        r.reserve(3, cells=[(0, 20 * nx + i) for i in range(10, 30)])
        r.T[0][30 * nx + 9] = BLOCK
        r.snapshot()
        self.assertEqual((got, r.T[0][30 * nx + 9], r.hardT[0][30 * nx + 9]), ([], BLOCK, BLOCK))

    def test_unused_cells_free_after_use(self):
        r, lane, rid = lane_board(anchors=[(0, 20 * 60 + 5)])
        nx = r.NX
        src, dst = [(0, 5 * nx + 30)], [(0, 35 * nx + 30)]
        self.assertIsNone(r.search(4, src, dst, False)[0])          # the lane is a wall
        p, _ = r.search(4, src, dst, False, relax=True)
        self.assertIsNone(p)                                        # relaxed too
        r.commit(1, [(0, 20 * nx + 4), (0, 20 * nx + 5), (0, 20 * nx + 6)], False, 0)
        self.assertEqual(r.reservations, {rid: (1, "used")})
        p, _ = r.search(4, src, dst, False)
        self.assertIsNotNone(p)
        self.assertIn((0, 20 * nx + 30), p)                        # through the freed lane
        # the owning net's own search is not banned
        self.assertIsNotNone(r.search(1, [(0, 20 * nx + 6)], [(0, 20 * nx + 50)], False)[0])

    def test_release_after_use_consistent(self):
        for release_when in ("used", "active", "restored"):
            r, lane, rid = lane_board(anchors=[(0, 20 * 60 + 5)])
            q, _, _ = lane_board(reserve=False)
            nx = r.NX
            for x in (r, q):
                x.commit(1, [(0, 20 * nx + 4), (0, 20 * nx + 5), (0, 20 * nx + 6)], False, 0)
            if release_when == "active":
                r.rip(1)
                q.rip(1)
                self.assertEqual(r.reservations, {rid: (1, "active")})
            for x in (r, q):
                x.commit(2, [(0, j * nx + 30) for j in range(10, 31)], False, 0)
            if release_when == "restored":
                r.rip(1)
                q.rip(1)
                r.commit(1, [(0, 20 * nx + 5)], False, 0)
                q.commit(1, [(0, 20 * nx + 5)], False, 0)
            r.release(rid)
            self.assertEqual(full_state(r), full_state(q), release_when)
            for net in (2, 1):
                r.rip(net)
                q.rip(net)
                self.assertEqual(full_state(r), full_state(q), release_when)
            self.assertEqual(grids_ml(r), [list(x) for lev in r._hard for x in lev] +
                             [list(r.hard_novia)])      # val = hard: no claim left anywhere

    def test_locks_over_a_reservation(self):
        for order in (0, 1):
            r, q = pair("legacy", 2, edge_margin=None)
            nx = r.NX
            for x in (r, q):
                x.snapshot()
                x.commit(3, [(0, 20 * nx + i) for i in range(5, 21)], False, 0)
            rid = r.reserve(5, cells=[(0, 20 * nx + i) for i in range(15, 35)])
            for x in (r, q):
                x.lock(3)
            r.lock(5)
            for x in (r, q):
                x.claim_disc(3, 0, 25, 20, 2, 3)           # a locked net's claim on the lane
                x.block_rect(2.8, 1.8, 3.0, 2.2)            # permanent, on the lane
                x.add_pad(4, (0,), 3.3, 2.0, 3.25, 1.95, 3.35, 2.05, 0)
            ends = [("unlock", 3), ("unlock", 5), ("release", rid)]
            if order:
                ends.reverse()
            for what, arg in ends:
                getattr(r, what)(arg)
                if what == "unlock" and arg == 3:
                    q.unlock(3)
            self.assertEqual((r.locked, r.reservations, r._L.rt_has_base(r._r)), ((), {}, 0))
            self.assertEqual(full_state(r), full_state(q), order)
            for x in (r, q):
                x.rip(3)
            self.assertEqual(full_state(r), full_state(q), order)

    def test_relax_never_crosses_a_used_reservation(self):
        nx, ny = 60, 40                                 # wall_board, with a reservation
        for reserve in (False, True):
            r = gridrouter.Router(nx, ny, 0.1, edge_margin=None, strict=True)
            r.on_warning = lambda kind, payload: None
            r.block_cells(1, 0, 0, nx - 1, ny - 1)
            pads = {}
            for name, net, xy in (("A", 1, ((0.1, 2.0), (5.8, 2.0))),
                                  ("B", 2, ((3.0, 0.5), (3.0, 3.5)))):
                pads[name] = []
                for k, (cx, cy) in enumerate(xy):
                    r.add_pad(net, (0,), cx, cy, cx - 0.05, cy - 0.05, cx + 0.05, cy + 0.05, 0)
                    cell = int(round(cy / 0.1)) * nx + int(round(cx / 0.1))
                    pads[name].append((cx, cy, (0,), [(0, cell)], "%s.%d" % (name, k)))
            r.snapshot()
            if reserve:
                rid = r.reserve(1, cells=[(0, 20 * nx + i) for i in range(1, 59)])
                s0 = (grids_ml(r), hard_ml(r))
            self.assertEqual(r.route_net(1, "A", pads["A"], False, 0), [])
            if not reserve:                             # control: B rips A
                self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), ["A"])
                continue
            self.assertEqual(r.reservations, {rid: (1, "used")})
            a = (dict(r.edges[1]), r.owned_count(1), grids_ml(r))
            self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), [])
            self.assertEqual((r.failed, r.rips), ([("B", "B.1")], 0))
            self.assertEqual((dict(r.edges[1]), r.owned_count(1), grids_ml(r)), a)
            # 7. rip restores: the grids of the reservation before A was routed
            r.rip(1)
            self.assertEqual(r.reservations, {rid: (1, "active")})
            self.assertEqual((grids_ml(r), hard_ml(r)), s0)
            self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), [])
            self.assertEqual(r.rips, 0)
            reason, detail = r.failures[("B", "B.1")]
            self.assertEqual(reason, "no_path")
            self.assertIn("reserved cells are never crossed: reservation %d of net 1" % rid,
                          detail)
            self.assertEqual(r.route_net(1, "A", pads["A"], False, 0), [])
            self.assertEqual(r.reservations, {rid: (1, "used")})
            r.release(rid)                              # and released B rips A again
            self.assertEqual(r.route_net(2, "B", pads["B"], False, 0), ["A"])

    def test_block_vias(self):
        for mode in ("legacy", "class"):
            r, q = pair(mode, 2)
            self.assertEqual(len(r.novia_planes), 1 if mode == "legacy" else 2)
            g0 = [[list(x) for x in lev] for lev in r._grid]
            box = r.block_vias(1.0, 1.0, 1.5, 1.2)             # permanent (None)
            q.block_rect(1.0, 1.0, 1.5, 1.2)
            self.assertEqual(box, (10, 10, 16, 12))
            self.assertEqual([[list(x) for x in lev] for lev in r._grid], g0)   # tracks: no
            self.assertEqual(planes_of(r), planes_of(q))                        # vias: as block_rect
            r.block_vias(2.0, 2.0, 2.2, 2.2, net=4)            # before the snapshot: permanent
            r.snapshot()
            r.rip(4)
            self.assertTrue(all(p[20 * r.NX + 21] for p in r.hard_novia_planes))
            p1 = planes_of(r)
            r.block_vias(3.0, 1.0, 3.2, 1.2, net=4)            # after: net 4's, rip removes it
            nv = [p[10 * r.NX + 31] for p in r.novia_planes]
            hv = [p[10 * r.NX + 31] for p in r.hard_novia_planes]
            self.assertEqual((nv, hv), ([1] * len(nv), [0] * len(hv)))
            r.rip(4)
            self.assertEqual(planes_of(r), p1)
            r.lock(4)
            with self.assertRaises(gridrouter.RouterError):
                r.block_vias(3.0, 1.0, 3.2, 1.2, net=4)
            for bad in ((0, 0, "x", 1), (0, 0, 1, float("nan"))):
                with self.assertRaises(ValueError):
                    r.block_vias(*bad)
            with self.assertRaises(ValueError):
                r.block_vias(9.0, 9.0, 9.5, 9.5)               # off the grid
            for bad in (0, BLOCK, True, 2.0):
                with self.assertRaises(ValueError):
                    r.block_vias(1, 1, 2, 2, net=bad)

    def test_area_and_arguments(self):
        nx, ny = 50, 40
        r = gridrouter.Router(nx, ny, 0.1, edge_margin=None, layers=[{}] * 3)
        q = gridrouter.Router(nx, ny, 0.1, edge_margin=None, layers=[{}] * 3)
        r.snapshot()
        q.snapshot()
        rid = r.reserve(2, area=(1.0, 1.0, 1.55, 1.2), layers=(0, 2))
        x = r.reservation(rid)
        self.assertEqual((x.kind, x.box, x.layers, x.anchors, x.state),
                         ("area", (10, 10, 15, 12), (0, 2), set(), "active"))
        q.claim_rect(2, (0, 2), 1.0, 1.0, 1.55, 1.2, 0.0, 0.0)
        self.assertEqual([[list(a) for a in lev] for lev in r._grid],
                         [[list(a) for a in lev] for lev in q._grid])   # claim_rect's cells
        r.commit(2, [(0, 11 * nx + 11)], False, 0)
        self.assertEqual(r.reservations[rid], (2, "active"))           # no anchors: never used
        rid2 = r.reserve(2, cells=[(1, 30 * nx + 5), (1, 30 * nx + 6)], power=1)
        rid3 = r.reserve(3, cells=[(1, 35 * nx + 5)])
        self.assertEqual((rid2, rid3), (rid + 1, rid + 2))
        self.assertEqual(r.reservation(rid2).rad, [r.r_track[0] + 1, r.r_track[1] + 1])
        self.assertEqual(r.release_net(2), [rid, rid2])
        self.assertEqual(r.release_net(2), [])
        self.assertEqual(r.reservations, {rid3: (3, "active")})
        r.release(rid3)
        self.assertEqual((r.reservations, r._L.rt_has_base(r._r)), ({}, 0))
        self.assertEqual(r.reserve(4, cells=[(0, 5)]), rid3 + 1)          # never reused
        bad = [dict(), dict(cells=[(0, 1)], area=(0, 0, 1, 1)), dict(cells=[]),
               dict(cells=[(3, 1)]), dict(cells=[(0, nx * ny)]), dict(cells=[(0, True)]),
               dict(cells=[(0, 1)], layers=(0,)), dict(area=(0, 0, 1)),
               dict(area=(0, 0, 1, float("inf"))), dict(area=(0, 0, 1, 1), layers=(3,)),
               dict(area=(0, 0, 1, 1), layers=()), dict(area=(0, 0, 1, 1), wide=True),
               dict(area=(0, 0, 1, 1), power=1), dict(area=(9, 9, 9.5, 9.5)),
               dict(cells=[(0, 1)], anchors=[(0, -1)]), dict(cells=[(0, 1)], anchors=5)]
        for kw in bad:
            with self.assertRaises(ValueError, msg=repr(kw)):
                r.reserve(4, **kw)
        for net in (0, -1, BLOCK, True, 1.5, None):
            with self.assertRaises(ValueError):
                r.reserve(net, cells=[(0, 1)])
            with self.assertRaises(ValueError):
                r.release_net(net)
        for rid_ in (0, 99, True, "1", None):
            with self.assertRaises(ValueError):
                r.release(rid_)
        with self.assertRaises(ValueError):
            r.reservation(99)
        # before the snapshot: used means ended (the copper is permanent)
        s = gridrouter.Router(nx, ny, 0.1, edge_margin=None)
        t = gridrouter.Router(nx, ny, 0.1, edge_margin=None)
        rid = s.reserve(2, cells=[(0, 10 * nx + i) for i in range(5, 15)])
        for x in (s, t):
            x.commit(2, [(0, 10 * nx + i) for i in range(5, 15)], False, 0)
        self.assertEqual((s.reservations, s._L.rt_has_base(s._r)), ({}, 0))
        self.assertEqual(full_state(s), full_state(t))
        # snapshot() ends a used reservation and keeps an active one, minus the anchors reached
        s.snapshot()
        a = s.reserve(2, cells=[(0, 20 * nx + i) for i in range(5, 15)])
        b = s.reserve(2, cells=[(0, 25 * nx + i) for i in range(5, 15)])
        s.commit(2, [(0, 20 * nx + i) for i in range(5, 15)], False, 0)
        s.commit(2, [(0, 25 * nx + 5)], False, 0)
        self.assertEqual(s.reservations, {a: (2, "used"), b: (2, "active")})
        s.snapshot()
        self.assertEqual(s.reservations, {b: (2, "active")})
        self.assertEqual(s.reservation(b).anchors, {(0, 25 * nx + 14)})
        s.commit(2, [(0, 25 * nx + 14)], False, 0)
        self.assertEqual(s.reservations, {b: (2, "used")})

    def test_no_plane_cut(self):
        nx, ny = 50, 30
        layers = [{}, {"mode": "links", "plane_net": 1, "outline": bytes([1]) * (nx * ny),
                       "min_neck": 0.0}, {}]
        r = gridrouter.Router(nx, ny, 0.1, edge_margin=None, layers=layers)
        q = gridrouter.Router(nx, ny, 0.1, edge_margin=None, layers=layers)
        for x in (r, q):
            x.on_warning = lambda kind, payload: None
            x.snapshot()
        cut0 = [list(p) for p in r.cut_planes]
        rid = r.reserve(2, area=(1.0, 1.0, 2.0, 2.0))               # every layer, In1.Cu too
        r.reserve(3, cells=[(1, 15 * nx + i) for i in range(5, 30)], wide=True)
        self.assertEqual([list(p) for p in r.cut_planes], cut0)
        self.assertEqual(r.plane_pieces(), q.plane_pieces())
        for x in (r, q):
            x.commit(2, [(1, 12 * nx + 12), (1, 12 * nx + 13)], False, 0)  # in the area
        self.assertEqual([list(p) for p in r.cut_planes], [list(p) for p in q.cut_planes])
        self.assertNotEqual([list(p) for p in r.cut_planes], cut0)
        r.release(rid)
        r.release_net(3)
        self.assertEqual(full_state(r), full_state(q))
        self.assertEqual([list(p) for p in r.cut_planes], [list(p) for p in q.cut_planes])


# -- 9. recording ---------------------------------------------------------------------------------
class Recording(unittest.TestCase):
    def test_round_trip(self):
        import os
        import tempfile
        from gridrouter import recorder
        from gridrouter import tracefile as tf
        from gridrouter.recorder import Recorder, TracedRouter
        d = tempfile.mkdtemp(prefix="gridrouter-res-")
        path = os.path.join(d, "res.grtrace")
        nx = 60
        r = TracedRouter(nx, 40, 0.1, edge_margin=None, strict=True, check=True)
        r.on_warning = lambda *a: None
        r.block_cells(1, 0, 0, nx - 1, 39)
        pre = r.reserve(4, cells=[(0, 5 * nx + i) for i in range(5, 20)])    # before attach
        r.snapshot()
        used = r.reserve(4, cells=[(0, 8 * nx + i) for i in range(5, 20)], anchors=[(0, 8 * nx + 5)])
        r.commit(4, [(0, 8 * nx + 5)], False, 0)
        self.assertEqual(r.reservations, {pre: (4, "active"), used: (4, "used")})
        rec = Recorder(path, major=2)
        rec.attach(r)
        seen = [dict(r.reservations)]
        a = r.reserve(1, cells=[(0, 20 * nx + i) for i in range(1, 59)])
        b = r.reserve(3, area=(0.5, 3.0, 1.0, 3.5), layers=(0,))
        seen.append(dict(r.reservations))
        pads = {"A": [(0.1, 2.0, (0,), [(0, 20 * nx + 1)], "A.0"),
                      (5.8, 2.0, (0,), [(0, 20 * nx + 58)], "A.1")],
                "B": [(3.0, 0.5, (0,), [(0, 5 * nx + 30)], "B.0"),
                      (3.0, 3.5, (0,), [(0, 35 * nx + 30)], "B.1")]}
        r.route_net(1, "A", pads["A"], False, 0)
        seen.append(dict(r.reservations))
        r.route_net(2, "B", pads["B"], False, 0)
        r.rip(1)
        seen.append(dict(r.reservations))
        r.rip(4)
        r.block_vias(2.0, 2.0, 2.5, 2.5)
        r.block_vias(4.0, 1.0, 4.2, 1.2, net=2)
        r.release(b)
        self.assertEqual(r.release_net(4), [pre, used])
        r.route_net(1, "A", pads["A"], False, 0)
        seen.append(dict(r.reservations))
        r.snapshot()                            # ends a (used)
        seen.append(dict(r.reservations))
        c = r.reserve(2, cells=[(0, 30 * nx + 5)], anchors=[])
        seen.append(dict(r.reservations))
        r.release(c)
        rec.close()
        tr = tf.read_trace(path)
        self.assertEqual(tr.errors, [])
        self.assertEqual(tf.check(tr), [])
        self.assertEqual(tf.replay(tr).reservations, r.reservations)
        tags = [c.tag for c in tr.chunks]
        self.assertEqual((tags.count("RSRV"), tags.count("RLSE"), tags.count("BVIA")), (5, 4, 2))
        self.assertLess(tags.index("GRDS"), tags.index("RSRV"))
        got = []                                # the state after each chunk, where it changes
        for k in range(len(tr.chunks)):
            st = tf.replay(tr, k).reservations
            if not got or got[-1] != st:
                got.append(st)
        for want in seen:
            self.assertIn(want, got)
        rs = [c.data for c in tr.chunks if c.tag == "RSRV"]
        self.assertEqual([(x.rid, x.net, x.kind, x.rflags) for x in rs],
                         [(pre, 4, 0, 2), (used, 4, 0, 3), (a, 1, 0, 2), (b, 3, 1, 2),
                          (c, 2, 0, 2)])
        self.assertEqual((rs[1].anchors, rs[1].cov), ([8 * nx + 5], [8 * nx + 5]))
        self.assertEqual((rs[3].box, rs[3].layers, rs[3].area), ((5, 30, 10, 35), 1,
                                                                 (0.5, 3.0, 1.0, 3.5)))
        bv = [c.data for c in tr.chunks if c.tag == "BVIA"]
        self.assertEqual([(x.net, x.nplanes, x.box) for x in bv],
                         [(BLOCK, 1, (20, 20, 26, 26)), (2, 1, (40, 10, 43, 12))])
        self.assertEqual([x.data.rid for x in tr.chunks if x.tag == "RLSE"], [b, pre, used, c])
        # format 1.0: refused at attach, and per call (nothing changes)
        r1 = TracedRouter(30, 30, 0.1)
        rec1 = Recorder(os.path.join(d, "v1.grtrace"))
        rec1.attach(r1)
        g = full_state(r1)
        for call in (lambda: r1.reserve(1, cells=[(0, 5)]), lambda: r1.release(1),
                     lambda: r1.release_net(1), lambda: r1.block_vias(1, 1, 2, 2)):
            with self.assertRaises(ValueError) as cm:
                call()
            self.assertIn("major=2", str(cm.exception))
        self.assertEqual((r1.reservations, full_state(r1)), ({}, g))
        rec1.close()
        self.assertFalse({"RSRV", "RLSE", "BVIA"} &
                         {c.tag for c in tf.read_trace(os.path.join(d, "v1.grtrace")).chunks})
        r2 = TracedRouter(30, 30, 0.1)
        r2.reserve(1, cells=[(0, 5)])
        self.assertEqual(recorder.format_major(r2), 2)
        rec2 = Recorder(os.path.join(d, "v1b.grtrace"))
        with self.assertRaises(ValueError) as cm:
            rec2.attach(r2)
        self.assertIn("reservations", str(cm.exception))
        rec2._w.close()
        # unrecorded: a TracedRouter is a Router
        r3, r4 = gridrouter.Router(30, 30, 0.1), TracedRouter(30, 30, 0.1)
        for x in (r3, r4):
            x.snapshot()
            x.reserve(2, cells=[(0, 100), (0, 101)])
            x.block_vias(1, 1, 1.3, 1.3, net=2)
        self.assertEqual(full_state(r3), full_state(r4))
        self.assertEqual(r4.release_net(2), [1])

    def test_check_warnings(self):
        import os
        import tempfile
        from gridrouter import tracefile as tf
        import test_trace as tt
        f = tt.sample_fields2()
        d = tempfile.mkdtemp(prefix="gridrouter-res-")
        nc = f["RUN "]["nx"] * f["RUN "]["ny"]
        good = dict(rid=1, net=3, kind=0, rflags=2, rad=[3, 5], cells=[5, 6], anchors=[5, 6],
                    cov=[5])

        def trace(extra):
            path = os.path.join(d, "c.grtrace")
            w = tf.TraceWriter(path, major=2)
            w.chunk("RUN ", tf.pack("RUN ", f["RUN "], 2))
            for tag, fields in extra:
                w.chunk(tag, tf.pack(tag, fields, 2))
            w.close()
            return tf.read_trace(path)
        area = dict(rid=2, net=4, kind=1, rflags=0, layers=1, box=(0, 0, 2, 2),
                    area=(0.0, 0.0, 0.2, 0.2))
        bvia = dict(net=BLOCK, nplanes=1, box=(0, 0, 1, 1), x0=0, y0=0, x1=0.1, y1=0.1)
        clean = trace([("RSRV", good), ("RSRV", area), ("BVIA", bvia), ("BVIA", dict(bvia, net=4)),
                       ("RLSE", dict(rid=2, net=4))])
        self.assertEqual(tf.check(clean), [])
        self.assertEqual(tf.replay(clean).reservations, {1: (3, "active")})
        cases = [([("RSRV", dict(good, net=0))], "net 0 outside"),
                 ([("RSRV", good), ("RSRV", good)], "rid 1 is not greater than 1"),
                 ([("RSRV", dict(good, rflags=4))], "unknown rflags"),
                 ([("RSRV", dict(good, rad=[3]))], "radii [3]"),
                 ([("RSRV", dict(good, rad=[3, 256]))], "radii"),
                 ([("RSRV", dict(area, box=(0, 0, 9999, 2)))], "outside the bounds"),
                 ([("RSRV", dict(area, layers=8))], "outside the bounds"),
                 ([("RSRV", dict(good, kind=2))], "unknown kind 2"),
                 ([("RSRV", dict(good, cells=[10 * nc]))], "cells cell out of range"),
                 ([("RSRV", dict(good, cov=[7]))], "not an anchor"),
                 ([("RLSE", dict(rid=1, net=3))], "reservation 1 is not live"),
                 ([("RSRV", good), ("RLSE", dict(rid=1, net=4))], "of net 3"),
                 ([("BVIA", dict(bvia, net=0))], "net 0 outside"),
                 ([("BVIA", dict(bvia, nplanes=0))], "outside the bounds"),
                 ([("BVIA", dict(bvia, box=(2, 0, 1, 1)))], "outside the bounds")]
        for extra, want in cases:
            self.assertIn(want, "\n".join(tf.check(trace(extra))), want)
        # derived states: CMIT uses, RIP restores, SNAP ends the used one
        cm = dict(f["CMIT"], net=3, path=[5, 6], copper_id=0)
        tr = trace([("RSRV", good), ("CMIT", cm)])
        self.assertEqual(tf.replay(tr).reservations, {1: (3, "used")})
        rip = dict(f["RIP "], net=3, removed=[0])
        tr = trace([("RSRV", good), ("CMIT", cm), ("RIP ", rip)])
        self.assertEqual(tf.replay(tr).reservations, {1: (3, "active")})
        tr = trace([("RSRV", good), ("CMIT", cm), ("SNAP", b"\0\0\0\0")])
        self.assertEqual(tf.replay(tr).reservations, {})
        tr = trace([("RSRV", dict(good, rflags=0)), ("CMIT", cm)])     # not snapped: ends
        self.assertEqual(tf.replay(tr).reservations, {})


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    for nl in (2, 4):
        s = STATS.get(nl)
        if s:
            print("%d layers: %d boards, %d steps (%d with a locked net, %d queued names of a "
                  "locked net skipped), %d rip-ups, %d locked names kept by the final rebuild; "
                  "every step identical to ref_router_ml, no locked net ripped"
                  % (nl, s["boards"], s["steps"], s["locked_steps"], s["held"], s["rips"],
                     s["skipped"]))
    for key in sorted(k for k in STATS if isinstance(k, str) and k.startswith("res ")):
        s = STATS[key]
        print("%s: %d boards, %d steps, %d reservations (%d times used, %d restored by a rip), "
              "%d rip-ups, %d failed pads; every step identical to ref_router_ml"
              % (key, s["boards"], s["steps"], s["reserved"], s["used"], s["restored"],
                 s["rips"], s["failed"]))
    if "unlock_res" in STATS:
        s = STATS["unlock_res"]
        print("release: %d random cases, %d reservations made at the start, %d extra operations "
              "(fixed copper, block_vias, snapshot, reserve, release), %d uses, %d restores; "
              "every grid identical to a router that never reserved or locked"
              % (s["cases"], s["res"], s["extra"], s["used"], s["restored"]))
    if "unlock" in STATS:
        print("unlock: %d random cases, %d operations while locked (%d permanent claims); every "
              "grid, ownership and bookkeeping identical to a router that never locked"
              % STATS["unlock"])
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
