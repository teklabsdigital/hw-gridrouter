# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""The fine-pitch escape planner, gridrouter.escape (RQ-2, README "Escape planner").

1. A synthetic 0.4 mm QFN (32 pins, an exposed pad, ground and supply pins, a 4-layer router
   with a GND plane on a links layer and a +3V3 plane on a "none" layer): every pin escaped or
   refused with an allowed reason; ground pins into the exposed pad, the same-net neighbours
   joined, the rest to vias; every planned via and stub keeps every clearance, checked here
   with this file's own geometry; then the plan laid in reserve mode (fixed vias, reserved
   stubs) and in commit mode (copper), each followed by routing every escaped net to a pad
   further out: no escaped net fails, and the copper (routed and fixed) keeps every clearance.
2. A synthetic TSSOP side (0.5 mm): the fine-pitch test (0.65 mm is not fine-pitch unless the
   caller names the part), pins with no net and no-connect pins skipped, a straight run into a
   series resistor, a lane for a no-via net towards its series part, a series part out of
   order (refused for it when no via is allowed), the series-order crossings.
3. The refusals: "blocked by <part>" (another part's pads in front of the pins), "blocked by
   net" for sites that pass the exact check but not the grid (a claim the input does not
   show), "no via site in reach", "would split <plane>" and the cumulative plane check (a site
   that splits a plane only together with the via accepted before it).  Each refusal's audit is
   confirmed here: the causes it names are re-measured with this file's own geometry, the grid
   values read back, the plane counted with a flood fill.
4. Determinism: the plan and report of scene 1 are identical with PYTHONHASHSEED 1 and 2 (two
   child processes).
5. Arguments: a rotated part, duplicate pins, apply's mode, another router, applying twice.

Run: python3 tests/test_escape.py   (GRIDROUTER_TEST_SCALE does not change it)
"""
import json
import math
import os
import subprocess
import sys
import types
import unittest

from common import BLOCK, HERE, gridrouter
from gridrouter import escape
from test_classes import pt_rect, pt_seg, seg_rect, seg_seg
from test_links import py_components

STATS = {}
G = 0.05
CLASSES = {"Default": {"track": 0.127, "clearance": 0.127, "via_dia": 0.45, "drill": 0.3},
           "Supply": {"track": 0.2, "clearance": 0.127, "via_dia": 0.45, "drill": 0.3}}
RULES = {"hole_clearance": 0.2, "hole_to_hole": 0.2, "edge_clearance": 0.2, "via_pad_dist": 0.2}
GND, P3 = 1, 2
TOL = 1e-6


# -- scenes ------------------------------------------------------------------------------------
def router(n=241, planes=True, **kw):
    layers = [{}, {"mode": "links", "plane_net": GND, "min_neck": 0},
              {"mode": "none", "plane_net": P3, "min_neck": 0}, {}] if planes else None
    extra = {} if layers is None else {"layers": layers}
    r = gridrouter.Router(n, n, G, classes=CLASSES, rules=RULES, **extra, **kw)
    r.on_warning = lambda *a: None
    r.set_net(GND, cls="Supply")
    r.set_net(P3, cls="Supply")
    return r


def qfn(r, cx=6.0, cy=6.0, n_side=8, pitch=0.4):
    """A QFN: n_side pins a side at pitch, 0.2 x 0.6 mm pads, a 2.6 mm exposed pad (GND), pins
    2 and 15 GND, 5, 6 and 20 +3V3, the rest one net each (10, 11, ...).  The pads are added
    to r.  Returns (Part, [(label, net, layers, box)])."""
    pads, names, net, k = [], {GND: "GND", P3: "+3V3"}, 10, 0
    for side in "TRBL":
        for t in range(n_side):
            off = (t - (n_side - 1) / 2) * pitch
            k += 1
            if side == "T":
                c, s = (cx + off, cy - 1.95), (0.2, 0.6)
            elif side == "B":
                c, s = (cx - off, cy + 1.95), (0.2, 0.6)
            elif side == "L":
                c, s = (cx - 1.95, cy - off), (0.6, 0.2)
            else:
                c, s = (cx + 1.95, cy + off), (0.6, 0.2)
            if k in (2, 15):
                n = GND
            elif k in (5, 6, 20):
                n = P3
            else:
                n, net = net, net + 1
                names[n] = "N%d" % n
            pads.append(escape.EscPad(str(k), n, (round(c[0], 4), round(c[1], 4)), s))
    ep = [escape.EscPad("EP", GND, (cx, cy), (2.6, 2.6))]
    out = []
    for p in pads + ep:
        x0, y0, x1, y1 = p.box()
        r.add_pad(p.net, p.layers, p.centre[0], p.centre[1], x0, y0, x1, y1, 0)
        out.append(("U1." + p.pin, p.net, p.layers, p.box()))
    part = escape.Part("U1", pads, body=(cx - 2.0, cy - 2.0, cx + 2.0, cy + 2.0), exposed=ep,
                       exposed_nets=(GND,), names=names, plane_nets=(GND, P3), reach=1.5)
    return part, out


def entry(r, net, layers, cx, cy, hw, hh, label):
    """A route_net entry of a pad (cells: its usable cell centres)."""
    nx = r.NX
    cells = []
    for j in range(int(round((cy - hh) / G)), int(round((cy + hh) / G)) + 1):
        for i in range(int(round((cx - hw) / G)), int(round((cx + hw) / G)) + 1):
            if cx - hw < i * G < cx + hw and cy - hh < j * G < cy + hh:
                cells += [(l, j * nx + i) for l in layers]
    return (cx, cy, tuple(layers), cells, label)


# -- this file's own geometry checks -------------------------------------------------------------
def cls_of(r, net):
    return r._ct.cls[r._class_of(net)]


def planned_copper(r, plan):
    """The plan's copper as ([(layer, seg, width, net)], [(x, y, dia, drill, net)])."""
    S, V = [], []
    for p in plan.pins.values():
        if p.kind in escape.ESCAPED and p.path:
            for a, b in zip(p.path, p.path[1:]):
                if a != b:
                    S.append((p.layer, (a[0], a[1], b[0], b[1]), p.width, p.net))
        if p.via is not None:
            V.append((p.via[0], p.via[1], p.via_size[0], p.via_size[1], p.net))
    return S, V


def copper_errors(r, pads, S, V):
    """Every pair of copper of different nets closer than the class rules allow: tracks S,
    vias V and pads [(label, net, layers, box)] (a track's piece inside its own pad is the pad's
    stub: a track that starts at its pad's centre is checked from there all the same)."""
    ru = r._ct.rules
    errs = []
    for k, (la, a, wa, na) in enumerate(S):
        ca = cls_of(r, na)["clearance"]
        for lb, b, wb, nb in S[k + 1:]:
            if na != nb and la == lb and seg_seg(a, b) < wa / 2 + wb / 2 + max(ca, cls_of(r, nb)["clearance"]) - TOL:
                errs.append(("seg-seg", na, a, nb, b))
        for x, y, dia, drill, nv in V:
            if nv != na:
                d = pt_seg(x, y, *a)
                if d < wa / 2 + dia / 2 + max(ca, cls_of(r, nv)["clearance"]) - TOL or \
                        d < wa / 2 + drill / 2 + ru["hole_clearance"] - TOL:
                    errs.append(("seg-via", na, a, nv, (x, y)))
        for label, npd, layers, box in pads:
            if npd != na and la in layers and seg_rect(a, box) < wa / 2 + max(ca, cls_of(r, npd)["clearance"]) - TOL:
                errs.append(("seg-pad", na, a, label))
    for k, (x, y, dia, drill, nv) in enumerate(V):
        cv = cls_of(r, nv)["clearance"]
        for x2, y2, dia2, drill2, nv2 in V[k + 1:]:
            d = math.hypot(x - x2, y - y2)
            if d < drill / 2 + drill2 / 2 + ru["hole_to_hole"] - TOL:
                errs.append(("hole-hole", nv, (x, y), nv2, (x2, y2)))
            if nv != nv2 and (d < dia / 2 + dia2 / 2 + max(cv, cls_of(r, nv2)["clearance"]) - TOL or
                              d < drill / 2 + ru["hole_clearance"] + dia2 / 2 - TOL):
                errs.append(("via-via", nv, (x, y), nv2, (x2, y2)))
        for label, npd, layers, box in pads:
            d = pt_rect(x, y, box)
            if d < max(dia / 2, drill / 2 + ru["hole_clearance"]) - TOL:
                errs.append(("via-in-pad", nv, (x, y), label))
            if npd != nv and (d < dia / 2 + max(cv, cls_of(r, npd)["clearance"]) - TOL or
                              d < dia / 2 + ru["via_pad_dist"] - TOL):
                errs.append(("via-pad", nv, (x, y), label))
    return errs


def routed_copper(r):
    """routes(sizes=True) without the pad stubs, and the fixed copper, as copper_errors
    takes them."""
    segs, vias = r.routes(sizes=True)
    stubs = {(net,) + tuple(st) for net, sts in r.stubs.items() for st in sts}
    S = [(s[0], s[1:5], s[5], s[6]) for s in segs if (s[6],) + s[:5] not in stubs]
    V = [(v[0], v[1], v[3], v[4], v[2]) for v in vias]
    for kind, net, layer, x0, y0, x1, y1, w, drill in r.fixed:
        if kind == "segment":
            S.append((layer, (x0, y0, x1, y1), w, net))
        else:
            V.append((x0, y0, w, drill, net))
    return S, V


def check_outcomes(tc, plan):
    for p in plan.pins.values():
        tc.assertIn(p.kind, escape.ESCAPED + ("refused", "skipped"), p)
        if p.kind == "refused":
            tc.assertTrue(any(p.reason.startswith(x) for x in escape.REASONS), p.reason)


def far_pads(r, plan, part, d=1.0):
    """For each pin that escaped by a via or a lane, a pad of its net d mm further out (on
    B.Cu after a via, on F.Cu after a lane).  Returns {net: (entry, (label, net, layers,
    box))}."""
    out = {}
    for q in part.pads:
        p = plan.pins[q.pin]
        if p.kind not in ("via", "lane"):
            continue
        end = p.via if p.kind == "via" else p.path[-1]
        ox = (end[0] - q.centre[0])
        oy = (end[1] - q.centre[1])
        if abs(ox) > abs(oy):
            ox, oy = math.copysign(1, ox), 0
        else:
            ox, oy = 0, math.copysign(1, oy)
        cx, cy = round(end[0] + ox * d, 2), round(end[1] + oy * d, 2)
        layer = 3 if p.kind == "via" else 0
        h = 0.15
        r.add_pad(p.net, (layer,), cx, cy, cx - h, cy - h, cx + h, cy + h, 0)
        out[p.net] = (entry(r, p.net, (layer,), cx, cy, h, h, "F%d" % p.net),
                      ("F%d" % p.net, p.net, (layer,), (cx - h, cy - h, cx + h, cy + h)))
    return out


def pin_entry(r, part, pin):
    q = next(x for x in part.pads if x.pin == pin)
    return entry(r, q.net, q.layers, q.centre[0], q.centre[1], q.size[0] / 2, q.size[1] / 2,
                 "U1." + pin)


# -- 1. the QFN ----------------------------------------------------------------------------------
class Qfn(unittest.TestCase):
    def test_plan(self):
        r = router()
        part, pads = qfn(r)
        plan = escape.plan(r, part)
        check_outcomes(self, plan)
        c = plan.counts()
        self.assertTrue(plan.fine_pitch)
        self.assertAlmostEqual(plan.pitch, 0.4)
        self.assertEqual(c.get("exposed_pad"), 2)
        self.assertEqual([p.pin for p in plan.pins.values() if p.kind == "joined"], ["6"])
        self.assertEqual(plan.pins["6"].joined_to, "5")
        self.assertGreaterEqual(c.get("via", 0), 24)
        for p in plan.pins.values():
            if p.kind == "via":
                self.assertEqual(p.exits, (1, 3), p)      # B.Cu, and In1 (links)
                self.assertTrue(r.via_ok(int(round(p.via[1] / G)) * r.NX + int(round(p.via[0] / G)), p.net))
        S, V = planned_copper(r, plan)
        self.assertEqual(copper_errors(r, pads, S, V), [])
        # the refused pins: the sites in reach taken by neighbours' escapes; the audit names
        # them, and each named conflict is real (this file's geometry, or the grid)
        for p in plan.pins.values():
            if p.kind == "refused":
                self.assertEqual(p.reason, "no via site in reach")
                self.assertIn("taken by the escapes of", p.detail)
                self.assertTrue(any(c[0] == "taken" for _, c in p.audit))
                self.assertGreater(audit_check(self, r, plan, part, pads, p).get("taken", 0), 0)
        STATS["qfn"] = c

    def route_after(self, mode):
        r = router()
        part, pads = qfn(r)
        plan = escape.plan(r, part)
        got = plan.apply(r, mode)
        far = far_pads(r, plan, part)
        r.snapshot()
        for net in sorted(far):
            pin = next(p.pin for p in plan.pins.values() if p.net == net and p.kind in ("via", "lane"))
            items = [pin_entry(r, part, pin), far[net][0]] + plan.pieces_of(net)
            r.route_net(net, "N%d" % net, r.cluster(net, items), False, 0)
        self.assertEqual(r.failed, [], r.failure_reasons())
        S, V = routed_copper(r)
        errs = copper_errors(r, pads + [f[1] for f in far.values()], S, V)
        self.assertEqual(errs, [], errs[:3])
        return r, plan, got, far

    def test_reserve_then_route(self):
        r, plan, got, far = self.route_after("reserve")
        vias = [p for p in plan.pins.values() if p.kind == "via"]
        self.assertEqual(got["mode"], "reserve")
        # a fixed via per via escape; the plane nets' stubs fixed too; the others reserved
        nfix = sum(f[0] == "via" for f in r.fixed)
        self.assertEqual(nfix, len(vias))
        for p in vias:
            if p.net in (GND, P3):
                self.assertNotIn(p.pin, got["reservations"])
            else:
                self.assertIn(p.pin, got["reservations"])
        # each routed net reached its reservation's anchor: the reservations are used now
        self.assertTrue(all(st == "used" for _, st in r.reservations.values()), r.reservations)
        # route_net laid only the stubs and the far legs; no via of its own at the planned ones
        for p in vias:
            if p.net not in (GND, P3):
                ij = (int(round(p.via[0] / G)), int(round(p.via[1] / G)))
                self.assertNotIn(ij, r.vias.get(p.net, ()))
        STATS["reserve"] = (len(vias), len(got["reservations"]), len(r.routes()[0]))

    def test_commit_then_route(self):
        r, plan, got, far = self.route_after("commit")
        vias = [p for p in plan.pins.values() if p.kind == "via"]
        self.assertEqual(r.fixed, [])
        self.assertEqual(sorted(got["committed"], key=int),
                         sorted([p.pin for p in plan.pins.values() if p.kind in
                                 ("via", "lane", "series", "joined", "exposed_pad")], key=int))
        for p in vias:
            ij = (int(round(p.via[0] / G)), int(round(p.via[1] / G)))
            self.assertIn(ij, r.vias[p.net])
        STATS["commit"] = (len(vias), len(r.routes()[0]))

    def test_planes_left_whole(self):
        r = router()
        part, _ = qfn(r)
        plan = escape.plan(r, part)
        plan.apply(r, "reserve")
        for layer, net, raw, er in r.plane_pieces():
            self.assertEqual((raw, er), (1, 1), (layer, net))
        self.assertEqual([w for w in r.warnings if w[0] == "plane_split"], [])


# -- 2. TSSOP sides ------------------------------------------------------------------------------
def tssop(r, pitch, nets, series=(), fine=False, no_via=(), x=3.0, y0=2.0, nc=()):
    """One TSSOP column on the left (pads 1.0 x 0.25 mm, long along x, the body to their
    right): pin k at (x, y0 + k * pitch) of net nets[k] (0: no net).  series: [(pin index,
    (cx, cy))] a 0.5 x 0.5 mm pad of R<k>, same net, added to r."""
    pads, out, names = [], [], {}
    for k, n in enumerate(nets):
        p = escape.EscPad(str(k + 1), n, (x, round(y0 + k * pitch, 4)), (1.0, 0.25),
                          nc=(k + 1) in nc)
        pads.append(p)
        if n:
            names[n] = "S%d" % n
            r.add_pad(n, (0,), p.centre[0], p.centre[1], *p.box(), 0)
            out.append(("U2." + p.pin, n, (0,), p.box()))
    ser = {}
    for k, (cx, cy) in series:
        s = escape.EscPad("1", nets[k], (cx, cy), (0.5, 0.5), ref="R%d" % (k + 1))
        r.add_pad(nets[k], (0,), cx, cy, *s.box(), 0)
        out.append(("R%d.1" % (k + 1), nets[k], (0,), s.box()))
        ser[str(k + 1)] = s
    body = (x + 0.4, y0 - 0.5, x + 4.0, y0 + len(nets) * pitch + 0.5)
    part = escape.Part("U2", pads, body=body, series=ser, names=names, fine_pitch=fine,
                       no_via=tuple(no_via), reach=1.2)
    return part, out


class Tssop(unittest.TestCase):
    def test_fine_pitch_test(self):
        r = router(n=161, planes=False)
        part, _ = tssop(r, 0.65, [21, 22, 23, 24])
        plan = escape.plan(r, part)
        self.assertFalse(plan.fine_pitch)            # 0.65 >= 2 x (0.127 + 0.127)
        self.assertEqual({p.kind for p in plan.pins.values()}, {"skipped"})
        self.assertIn("not fine-pitch", plan.pins["1"].detail)
        r = router(n=161, planes=False)
        part, _ = tssop(r, 0.65, [21, 22, 23, 24], fine=True)
        plan = escape.plan(r, part)                   # named fine-pitch by the caller
        self.assertTrue(plan.fine_pitch)
        self.assertEqual(plan.counts(), {"via": 4})

    def test_series_lane_order(self):
        r = router(n=161, planes=False)
        nets = [31, 0, 32, 33, 34, 35, 36, 37]
        # pin 1 straight into R1; pin 3 (no-via net 32) to R3 above its axis: a lane; pins 5
        # and 6 have their series parts the other way round (6's above 5's): 6 is out of
        # order, and its net may have no via: refused; pin 4 no-connect; pin 2 no net
        series = [(0, (1.6, 2.0)), (2, (1.4, 2.75)), (4, (1.5, 4.0)), (5, (1.5, 3.4))]
        part, pads = tssop(r, 0.5, nets, series=series, no_via=(32, 35), nc=(4,))
        plan = escape.plan(r, part)
        check_outcomes(self, plan)
        P = plan.pins
        self.assertEqual((P["2"].kind, P["2"].detail), ("skipped", "no net"))
        self.assertEqual((P["4"].kind, P["4"].detail), ("skipped", "no-connect"))
        self.assertEqual((P["1"].kind, P["1"].target), ("series", "R1.1"))
        self.assertEqual(P["1"].path[0], (3.0, 2.0))
        self.assertLess(P["1"].path[-1][0], 1.6 + 0.25 + TOL)
        self.assertEqual((P["3"].kind, P["3"].target), ("lane", "R3.1"))
        self.assertEqual(plan.crossings, {"L": 1})
        self.assertEqual(P["5"].kind, "series")       # the order-keeping one
        self.assertEqual(P["6"].kind, "refused")
        self.assertEqual(P["6"].reason, "series part out of order")
        # independent: the straight runs of 5 and 6 to their series pads cross
        a = part.pads[4].centre + part.series["5"].centre
        b = part.pads[5].centre + part.series["6"].centre
        self.assertEqual(seg_seg(a, b), 0.0)
        S, V = planned_copper(r, plan)
        self.assertEqual(copper_errors(r, pads, S, V), [])
        # pins 7 and 8 (vias allowed, no series part) to vias
        self.assertEqual((P["7"].kind, P["8"].kind), ("via", "via"))
        STATS["tssop"] = plan.counts()


# -- 3. the refusals -----------------------------------------------------------------------------
def audit_check(tc, r, plan, part, pads, p):
    """confirm_audit for one pin, asserting that every cause is confirmed.  Returns {cause
    kind: count}."""
    seen, bad = confirm_audit(r, plan, pads, p)
    tc.assertEqual(bad, [], bad[:3])
    return seen


def confirm_audit(r, plan, pads, p):
    """Re-measure each cause in refused pin p's audit with this file's geometry and the grid
    (pads: [(label, net, layers, box)], the caller's own list): a pad cause is a real
    clearance or no-via-zone shortfall, a grid cause a held cell, a split a real split (flood
    fill), a "taken" cause a real conflict with the named pin's planned escape (exact rules;
    "grid": within one cell of the claim distance).  Returns ({cause kind: count},
    [(candidate, cause, why) not confirmed]).  Also used by the KA-2 test."""
    ru = r._ct.rules
    G = r.G
    c = cls_of(r, p.net)
    byname = {}
    for lab, n, layers, box in pads:
        byname.setdefault(lab, []).append((n, box))
    seen, bad = {}, []
    for cand, cause in p.audit:
        kind = cause[0]
        seen[kind] = seen.get(kind, 0) + 1
        ok = True
        if kind == "grid_via":
            ok = not r.via_ok(cause[1], p.net)
        elif kind == "grid_lane":
            layer, idx = cause[1]
            v = r._grid[c["level"]][layer][idx]
            ok = v not in (0, p.net) and v == cause[2]
        elif kind == "pad":
            ok = False
            for n, box in byname.get(cause[1], ()):
                cp = cls_of(r, n)["clearance"]
                if len(cause) == 5:         # a stub segment too close to another net's pad
                    ok = ok or (n != p.net and seg_rect(cause[4], box) <
                                c["track"] / 2 + max(c["clearance"], cp) - TOL)
                else:                       # the via too close to the pad (or in its zone)
                    d = pt_rect(cand[0] * G, cand[1] * G, box)
                    need = max(c["via_dia"] / 2, c["drill"] / 2 + ru["hole_clearance"])
                    if n != p.net:
                        need = max(need, c["via_dia"] / 2 + max(c["clearance"], cp),
                                   c["via_dia"] / 2 + ru["via_pad_dist"])
                    ok = ok or d < need - TOL
        elif kind == "split":
            pl = next(x for x in r._lk.planes if "%s (" % r.layer_names[x["layer"]] in cause[1])
            ok = plane_split_py(r, pl, plan, cand, p.net)
        elif kind == "taken":
            ok = taken_conflict(r, plan, p, cause)
        if not ok:
            bad.append((cand, cause[:3], kind))
    return seen, bad


def taken_conflict(r, plan, p, cause):
    """Is candidate (kind, cell points) of pin p really in conflict with the planned escape
    of pin cause[1]?  Exact rules for "via-via", "via-track", "track-track"; "grid": a cell of
    one within the other's claim distance plus one cell."""
    _, pin, what, kind, cps = cause
    G, ru = r.G, r._ct.rules
    x = plan.pins[pin]
    ca, cb = cls_of(r, p.net), cls_of(r, x.net)
    cl = max(ca["clearance"], cb["clearance"])
    pts = [(i * G, j * G) for i, j in cps]
    segs = [(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]) if a != b]
    xsegs = [(a[0], a[1], b[0], b[1]) for a, b in zip(x.path, x.path[1:]) if a != b]
    via = pts[-1] if kind == "via" else None
    if what == "via-via":
        if via is None or x.via is None:
            return False
        d = math.hypot(via[0] - x.via[0], via[1] - x.via[1])
        return d < ca["drill"] / 2 + cb["drill"] / 2 + ru["hole_to_hole"] - TOL or \
            (p.net != x.net and (d < ca["via_dia"] / 2 + cb["via_dia"] / 2 + cl - TOL or
                                 d < ca["drill"] / 2 + ru["hole_clearance"] + cb["via_dia"] / 2 - TOL or
                                 d < cb["drill"] / 2 + ru["hole_clearance"] + ca["via_dia"] / 2 - TOL))
    if what == "via-track":
        pairs = []
        if via is not None:
            pairs += [(via, ca, s, cb) for s in xsegs]
        if x.via is not None:
            pairs += [(x.via, cb, s, ca) for s in segs]
        return any(pt_seg(v[0], v[1], *s) < ct["track"] / 2 + cv["via_dia"] / 2 + cl - TOL or
                   pt_seg(v[0], v[1], *s) < ct["track"] / 2 + cv["drill"] / 2 + ru["hole_clearance"] - TOL
                   for v, cv, s, ct in pairs)
    if what == "track-track":
        return any(seg_seg(s, t) < ca["track"] / 2 + cb["track"] / 2 + cl - TOL
                   for s in segs for t in xsegs)
    if what == "grid":
        # the candidate's cells against the other's copper (its via, its path), and the
        # other's path against the candidate's via
        lim_t = ca["track"] / 2 + cb["track"] / 2 + cl + G
        cells = [(i * G, j * G) for i, j in escape._raster(list(cps))]
        if x.via is not None and any(
                math.hypot(u - x.via[0], v - x.via[1]) <
                max(cb["via_dia"] / 2 + cl, cb["drill"] / 2 + ru["hole_clearance"]) + ca["track"] / 2 + G
                for u, v in cells):
            return True
        if x.layer == p.layer and any(pt_seg(u, v, *s) < lim_t for u, v in cells for s in xsegs):
            return True
        if via is not None and any(
                pt_seg(via[0], via[1], *s) <
                max(ca["via_dia"] / 2 + cl, ca["drill"] / 2 + ru["hole_clearance"]) + cb["track"] / 2 + G
                for s in xsegs):
            return True
        return False
    return False


def plane_split_py(r, pl, plan, site, net):
    """Python flood fill: does a via of net at cell site (the disc of its antipad), with the
    plan's accepted vias, raise the piece count of plane pl?"""
    nx, ny = r.NX, r.NY
    G = r.G
    base = bytearray(1 if pl["outline"][k] and not r.cut_planes[pl["p"]][k] else 0
                     for k in range(nx * ny))

    def cut(s, i, j, n):
        for dx, dy in gridrouter.disc(r._cut_via_r(pl, r._class_of(n))):
            if 0 <= i + dx < nx and 0 <= j + dy < ny:
                s[(j + dy) * nx + i + dx] = 0
    acc = bytearray(base)
    for p in plan.pins.values():
        if p.via is not None:
            cut(acc, int(round(p.via[0] / G)), int(round(p.via[1] / G)), p.net)
    before = py_components(nx, ny, acc)
    cut(acc, site[0], site[1], net)
    return py_components(nx, ny, acc) > before


class Refusals(unittest.TestCase):
    def single(self, r, cx=3.0, cy=2.0, net=41, reach=1.0, others=(), name="X"):
        """One fine-pitch pin (named) on the top side of a small body below it."""
        p = escape.EscPad("1", net, (cx, cy), (0.2, 0.6))
        r.add_pad(net, (0,), cx, cy, *p.box(), 0)
        pads = [("U3.1", net, (0,), p.box())]
        for o in others:
            r.add_pad(o.net, o.layers, o.centre[0], o.centre[1], *o.box(), 0)
            pads.append(("%s.%s" % (o.ref, o.pin), o.net, o.layers, o.box()))
        part = escape.Part("U3", [p], body=(cx - 0.5, cy + 0.4, cx + 0.5, cy + 1.4), fine_pitch=True,
                           names={net: name, 77: "N77", 90: "J9net", GND: "GND"}, others=list(others),
                           reach=reach)
        return part, pads

    def test_blocked_by_part(self):
        r = router(n=121, planes=False)
        j9 = escape.EscPad("1", 90, (3.0, 0.9), (3.0, 1.0), ref="J9")
        part, pads = self.single(r, others=[j9])
        plan = escape.plan(r, part)
        p = plan.pins["1"]
        self.assertEqual((p.kind, p.reason), ("refused", "blocked by J9"))
        seen = audit_check(self, r, plan, part, pads, p)
        self.assertGreater(seen.get("pad", 0), 0)
        STATS["blocked_part"] = seen

    def test_blocked_by_net_grid_only(self):
        """Sites that pass the exact check but not the grid: a claim of net 77 the input does
        not show (no pad, no copper given) holds the cells in front of the pin."""
        r = router(n=121, planes=False)
        r.claim_rect(77, (0, 1), 1.5, 0.0, 4.5, 1.55, 0.0, 0.0)
        part, pads = self.single(r)
        plan = escape.plan(r, part)
        p = plan.pins["1"]
        self.assertEqual((p.kind, p.reason), ("refused", "blocked by net N77"))
        seen = audit_check(self, r, plan, part, pads, p)
        self.assertGreater(seen.get("grid_via", 0) + seen.get("grid_lane", 0), 0)
        # those sites pass the exact check: the planner's own via check finds nothing there
        pl = escape._Planner(r, part, 40)
        pl.obstacles()
        q = part.pads[0]
        c = escape.classes_from_router(r, [41])[41]
        n_exact_ok = 0
        for cand, cause in p.audit:
            if cause[0] == "grid_via":
                i, j = cause[1] % r.NX, cause[1] // r.NX
                ok = pl.via_exact(i * G, j * G, 41, c, (pl.pads, pl.cu)) is None
                n_exact_ok += ok
                if ok:          # and this file's geometry agrees
                    self.assertGreaterEqual(pt_rect(i * G, j * G, q.box()),
                                            max(0.225, 0.15 + RULES["hole_clearance"]) - TOL)
        self.assertGreater(n_exact_ok, 0)
        STATS["blocked_grid"] = (seen, n_exact_ok)

    def test_no_site_in_reach(self):
        r = router(n=121, planes=False)
        part, pads = self.single(r, reach=0.3)
        plan = escape.plan(r, part)
        p = plan.pins["1"]
        self.assertEqual((p.kind, p.reason), ("refused", "no via site in reach"))
        seen = audit_check(self, r, plan, part, pads, p)
        # only the part's own pad, its no-via zone and the edge
        self.assertTrue(set(seen) <= {"pad", "grid_via", "grid_lane", "bounds"}, seen)
        for cand, cause in p.audit:
            if cause[0] == "pad":
                self.assertEqual(cause[2], "U3")
        STATS["no_site"] = seen

    def bridge_router(self, half, xa, xb):
        """In1 (links, GND plane, min_neck 0): two halves joined by a bridge |x - 3| <= half
        between y 0.9 and 1.5; in those rows vias only from x = xa to xb (block_vias)."""
        layers = [{}, {"mode": "links", "plane_net": GND, "min_neck": 0,
                       "keepout": [[(0, 0.9), (3 - half, 0.9), (3 - half, 1.5), (0, 1.5)],
                                   [(3 + half, 0.9), (6.1, 0.9), (6.1, 1.5), (3 + half, 1.5)]]},
                  {}]
        r = gridrouter.Router(121, 121, G, classes=CLASSES, rules=RULES, layers=layers)
        r.on_warning = lambda *a: None
        r.block_vias(0, 0.9, xa - 0.075, 1.5)
        r.block_vias(xb + 0.075, 0.9, 6.0, 1.5)
        return r

    def test_would_split(self):
        r = self.bridge_router(0.3, 3.0, 3.0)
        part, pads = self.single(r, reach=0.6)
        plan = escape.plan(r, part)
        p = plan.pins["1"]
        self.assertEqual((p.kind, p.reason), ("refused", "would split In1.Cu (GND)"))
        seen = audit_check(self, r, plan, part, pads, p)
        self.assertGreater(seen.get("split", 0), 0)
        self.assertEqual(r.plane_pieces()[0][2], 1)
        STATS["split"] = seen

    def test_cumulative_split(self):
        """Two pins over a bridge that one via leaves whole and two vias cut: the first pin's
        via is accepted, the second pin's sites over the bridge are dropped (each of them alone
        would not split it); with only the bridge in reach it is refused."""
        r = self.bridge_router(0.6, 2.65, 3.35)
        pa = escape.EscPad("1", 41, (2.75, 2.0), (0.2, 0.6))
        pb = escape.EscPad("2", 42, (3.25, 2.0), (0.2, 0.6))
        pads = []
        for q in (pa, pb):
            r.add_pad(q.net, (0,), q.centre[0], q.centre[1], *q.box(), 0)
            pads.append(("U3." + q.pin, q.net, (0,), q.box()))
        r.block_vias(0, 0, 6.0, 0.85)                  # only the bridge is in reach
        part = escape.Part("U3", [pa, pb], body=(2.2, 2.4, 3.8, 3.4), fine_pitch=True,
                           names={41: "A", 42: "B", GND: "GND"}, reach=1.0)
        plan = escape.plan(r, part)
        a, b = plan.pins["1"], plan.pins["2"]
        self.assertEqual(a.kind, "via")
        self.assertEqual((b.kind, b.reason), ("refused", "would split In1.Cu (GND)"))
        splits = [cand for cand, cause in b.audit if cause[0] == "split"]
        self.assertTrue(splits)
        pl = r._lk.planes[0]
        empty = escape.Plan(part, {}, 0, True, {}, 0, [])
        alone = [s for s in splits if not plane_split_py(r, pl, empty, s, 42)]
        self.assertTrue(alone, "every dropped site splits the plane on its own: not cumulative")
        for s in splits:
            self.assertTrue(plane_split_py(r, pl, plan, s, 42))
        STATS["cumulative"] = (len(splits), len(alone))


    def test_exact_and_disc_apart(self):
        """The exact cut of a fixed via and the disc of a router via are tested apart: a ring
        of exact cut cells that leaves an island splits the plane, though the ring together
        with a disc that fills the island does not (the miss KA-1 showed)."""
        r = router(n=121)
        part, _ = self.single(r)
        pl = [q for q in r._lk.planes if q["net"] == GND][0]
        planner = escape._Planner(r, part, 40)
        planner.cuts = None              # as assign() starts it
        ci, cj = 60, 60
        ring = sorted((cj + dy) * r.NX + ci + dx for dx in range(-4, 5) for dy in range(-4, 5)
                      if 6.25 <= dx * dx + dy * dy < 12.25)
        centre = cj * r.NX + ci
        self.assertTrue(r._plane_test(pl, ring, [0] * len(ring))[0])
        self.assertFalse(r._plane_test(pl, ring + [centre], [0] * len(ring) + [2])[0])
        planner.plane_cuts = lambda o: {pl["p"]: (ring + [centre], [0] * len(ring) + [2])}
        o = types.SimpleNamespace(via=(ci, cj), pin=part.pads[0])
        self.assertEqual(planner.plane_check(o), "In1.Cu (GND)")
        # the disc alone (a hole) splits nothing
        planner.plane_cuts = lambda o: {pl["p"]: ([centre], [2])}
        self.assertIsNone(planner.plane_check(o))

# -- 4. determinism ------------------------------------------------------------------------------
def dump():
    """The plan and report of scene 1, as JSON on stdout (for the hash-seed check)."""
    r = router()
    part, _ = qfn(r)
    plan = escape.plan(r, part)
    rows = plan.report()
    rows["audit"] = {p.pin: [[repr(c), repr(x)] for c, x in p.audit] for p in plan.pins.values()}
    rows["text"] = plan.text()
    print(json.dumps(rows, sort_keys=True))


class Determinism(unittest.TestCase):
    def test_hash_seeds(self):
        outs = []
        for seed in ("1", "2"):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            out = subprocess.run([sys.executable, os.path.join(HERE, "test_escape.py"), "--dump"],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            outs.append(out.stdout)
        self.assertEqual(outs[0], outs[1])
        self.assertIn('"counts"', outs[0])
        STATS["determinism"] = len(outs[0])


# -- 5. arguments --------------------------------------------------------------------------------
class Arguments(unittest.TestCase):
    def test_checks(self):
        r = router(n=121, planes=False)
        p = escape.EscPad("1", 41, (3.0, 2.0), (0.2, 0.6))
        with self.assertRaises(ValueError):
            escape.plan(r, escape.Part("U", [p], rotation=45))
        with self.assertRaises(ValueError):
            escape.plan(r, escape.Part("U", [p, p]))
        with self.assertRaises(ValueError):
            escape.plan(r, escape.Part("U", []))
        with self.assertRaises(ValueError):
            escape.plan(r, "U")
        r.add_pad(41, (0,), 3.0, 2.0, *p.box(), 0)
        plan = escape.plan(r, escape.Part("U", [p], rotation=270, fine_pitch=True,
                                          body=(2.5, 2.4, 3.5, 3.4)))
        self.assertEqual(plan.pins["1"].kind, "via")
        with self.assertRaises(ValueError):
            plan.apply(r, "lay")
        with self.assertRaises(ValueError):
            plan.apply(router(n=121, planes=False), "reserve")
        plan.apply(r, "reserve")
        with self.assertRaises(ValueError):
            plan.apply(r, "reserve")
        with self.assertRaises(ValueError):
            escape.classes_from_router(gridrouter.Router(20, 20, 0.1), [1])
        self.assertEqual(escape.classes_from_router(r, [41, 0]), {41: CLASSES["Default"]})


def tearDownModule():
    print("\nescape planner: %s" % ", ".join("%s %s" % kv for kv in sorted(STATS.items())))


if __name__ == "__main__":
    if sys.argv[1:] == ["--dump"]:
        dump()
        sys.exit(0)
    unittest.main(verbosity=2)
