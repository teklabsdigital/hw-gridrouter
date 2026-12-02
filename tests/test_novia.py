"""RQ-7.2 planted test: does today's "novia = 2" trick keep a no-via net free of vias
when its route_net rips up another net?

The dongle's board generator routes some nets with no via at all.  It has no router
option for that, so it masks the whole no-via grid by hand around one route_net
call (gen_pcb.py, the CAN bus and "top only" nets):

    saved = bytes(r.novia)
    ctypes.memset(r.novia, 2, r.NC)             # 2: no via anywhere
    r.route_net(net, name, pads, wide, power)
    live = bytes(r.novia)                       # cells the router rewrote keep their value
    ctypes.memmove(r.novia, bytes(o if v == 2 else v for v, o in zip(live, saved)), r.NC)

The question: when that route_net rips up a victim net (after snapshot()), rt_rip
recomputes the no-via cells of the victim's vias as hard_novia || other owners
(gridrouter.c, rt_rip), which sets the masked 2 back to 0 there.  A later pad of
the same route_net call may then put a via on those cells.

The scenario is built so the question is really asked: net N (3 pads on F.Cu and
B.Cu) has to cross victim V's F.Cu track, V owns a via beside N's crossing, and N's
third pad is on B.Cu only, so N can reach it only through a via.  The test fails
if V is not ripped by N's route_net or if the rip resets no masked cell.

Documented finding (2026-12-01, milestone M0): LEAKS.  V is ripped, 148 masked
cells around V's former via go back to 0, and N's third pad is reached through a
via on one of them, (122, 57), which stays in N's copper after the caller's
restore.  Since M5 the test asserts that the trick still leaks: it documents why
callers should switch to the router's own option.

M5 (RQ-7.1): the same scenario with the no_via option instead of the mask, both as
the net's setting (set_net(N, no_via=True)) and as route_net's argument: V is still
ripped, and N gets no via at all, also after the rip-up; its B.Cu-only pad fails
with reason no_path, naming no_via.
"""
import ctypes
import unittest

from common import gridrouter, pad_cells

NX, NY = 140, 100
N, V = 1, 2
FINDING = {}


def build():
    """The board: V routed after snapshot() with a via beside where N must cross."""
    r = gridrouter.Router(NX, NY, 0.1)
    r.block_cells(0, 125, 0, NX - 1, NY - 1)       # F.Cu closed on the right: V's wall is complete

    def pad(net, layers, cx, cy, label):
        box = (cx - 0.15, cy - 0.15, cx + 0.15, cy + 0.15)
        r.add_pad(net, layers, cx, cy, *box, 0)
        return [cx, cy, layers, box, label]

    va = pad(V, (0,), 0.8, 5.0, "V.A")
    vb = pad(V, (1,), 13.2, 5.0, "V.B")             # B.Cu only: V's track ends in a via
    p0 = pad(N, (0,), 11.5, 1.5, "N.0")
    p1 = pad(N, (0,), 11.5, 8.5, "N.1")             # across V's F.Cu track from N.0
    p2 = pad(N, (1,), 13.0, 9.0, "N.2")             # B.Cu only: reachable only through a via
    for p, net in ((va, V), (vb, V), (p0, N), (p1, N), (p2, N)):
        p[3] = pad_cells(r, net, p[2], p[3], NX)
    r.snapshot()
    r.route_net(V, "V", [va, vb], False, 0)
    r._test_v_pads = [va, vb]
    return r, [p0, p1, p2]


class NoViaMask(unittest.TestCase):
    def test_planted_rip(self):
        r, pads = build()
        self.assertEqual(r.failed, [], "V must route")
        self.assertEqual(len(r.vias.get(V, ())), 1, "V must own exactly one via")
        (vi, vj), = r.vias[V]

        resets = []                                 # (net, cells the rip set from 2 to 0)
        rip = r.rip

        def watched_rip(net):
            before = bytes(r.novia)
            out = rip(net)
            after = bytes(r.novia)
            resets.append((net, {k for k in range(r.NC) if before[k] == 2 and after[k] == 0}))
            return out
        r.rip = watched_rip

        # the caller's trick, exactly as gen_pcb.py does it
        saved = bytes(r.novia)
        ctypes.memset(r.novia, 2, r.NC)
        ripped = r.route_net(N, "N", pads, False, 0)
        live = bytes(r.novia)
        ctypes.memmove(r.novia, bytes(o if v == 2 else v for v, o in zip(live, saved)), r.NC)
        del r.rip

        # the scenario must exercise the question
        self.assertEqual(ripped, ["V"], "N's route_net did not rip V")
        self.assertEqual([n for n, _ in resets], [V])
        reset = resets[0][1]
        self.assertTrue(reset, "the rip reset no masked no-via cell")
        self.assertIn(vj * NX + vi, reset, "V's own via cell was not reset")
        # N's crossing passes beside V's former via (within 1.5 mm)
        path0 = r.log["N"][0][1]
        self.assertLess(min(abs(idx % NX - vi) + abs(idx // NX - vj) for _, idx in path0), 15)

        nvias = sorted(r.vias.get(N, ()))
        leaked = [v for v in nvias if v[1] * NX + v[0] in reset]
        outcome = "leaks" if nvias else "holds"
        FINDING.update(outcome=outcome, reset=len(reset), victim_via=(vi, vj), vias=nvias,
                       on_reset=leaked, failed=list(r.failed))
        # the documented finding: the trick leaks a via onto a cell the rip reset (every
        # other cell was masked)
        self.assertEqual(outcome, "leaks")
        self.assertEqual(leaked, nvias)

    def check_no_via(self, r, ripped, how):
        self.assertEqual(ripped, ["V"], how + ": N's route_net did not rip V")
        self.assertEqual(r.vias.get(N, set()), set(), how + ": a via of the no_via net")
        self.assertTrue(all(len({c[0] for c in p}) == 1 for _, p, _, _ in r.log["N"]), how)
        self.assertEqual(r.failed, [("N", "N.2")], how)
        reason, detail = r.failures[("N", "N.2")]
        self.assertEqual(reason, "no_path", how)
        self.assertIn("no_via", detail, how)
        FINDING.setdefault("flag", []).append((how, sorted(r.vias.get(N, ())), detail))

    def test_no_via_setting(self):
        r, pads = build()
        r.set_net(N, no_via=True)
        self.check_no_via(r, r.route_net(N, "N", pads, False, 0), "set_net(no_via=True)")
        # V routed again after the rip: its via comes back, N still has none
        r.route_net(V, "V", [p for p in r._test_v_pads], False, 0)
        self.assertEqual(r.vias.get(N, set()), set())

    def test_no_via_argument(self):
        r, pads = build()
        self.check_no_via(r, r.route_net(N, "N", pads, False, 0, no_via=True),
                          "route_net(no_via=True)")


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    if FINDING:
        f = FINDING
        print("RQ-7.2 planted test: %s" % f["outcome"].upper())
        print("  victim V ripped by N's route_net; %d masked no-via cells around V's via %s reset to 0"
              % (f["reset"], f["victim_via"]))
        if f["outcome"] == "leaks":
            print("  vias of the no-via net N after the caller's restore: %s (on reset cells: %s)"
                  % (f["vias"], f["on_reset"]))
        else:
            print("  no via of the no-via net N; failed: %s" % (f["failed"],))
        for how, vias, detail in f.get("flag", ()):
            print("no_via option (M5), %s: HOLDS: V ripped, vias of N %s; N.2 failed: no_path, %s"
                  % (how, vias, detail))
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
