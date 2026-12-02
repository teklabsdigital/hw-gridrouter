# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Fine-pitch escape planner (RQ-2; README "Escape planner").

Plans, for each signal pin of one fine-pitch part (a QFN, a TSSOP side), how it leaves the
pad row, before the board is routed:

  * fixed choices first: a ground pin straight into the exposed pad; a pin joined to a
    same-net neighbour along the row; a straight run on the pin's axis into its series part;
  * then via sites: staggered rows of candidate sites on grid cells outside the pad row, each
    reached by an octilinear stub (out of the pad, then a 45-degree leg, or the other way
    round).  A site is kept only if the via passes the exact geometry check (clearances in
    mm to every pad and to the copper given, the pad no-via zone, the body) and the router's
    own via_ok for the net's via size, and its stub passes the exact check and is free on the
    net's track level.  An order-preserving dynamic programme then gives each side's pins
    their sites (no two escapes cross, every pair keeps its clearance, exactly and on the
    grid);
  * a pin that may not have a via (no_via) or goes to a series part that is not straight
    ahead gets a lane: a straight run out of the pad row, as far as it is free, that route_net
    carries on from;
  * the chosen vias are checked cumulatively, in that order, with rt_plane_split on every
    plane of another net (links layers and "none" layers with a plane_net), each against the
    plane with the vias accepted before it (rt_plane_split's base), once with the exact cuts of
    fixed vias and once with the discs of router vias: a site that would split a
    plane is dropped for the pin's next site, and the pin is refused with "would split
    <plane>" if every site does; apply() lays the vias in that order.

The plan says, per pin, how it escaped or why not ("no via site in reach", "blocked by <part
or net>", "series part out of order", "would split <plane>"), with the candidates each refusal
rests on (an audit a caller can check independently), and the series-order crossings of
each side.  Plan.apply(router, mode) lays it:

  * mode="reserve": each via with add_fixed_via, its stub (and each lane) kept free with
    reserve(cells=..., anchors=[the via's (or lane end's) cell]), so route_net only has to
    reach the via; the fixed choices (exposed pad, neighbour join, straight series run) and
    the whole escape of a plane net (nothing routes a plane net's pins) with
    add_fixed_segment;
  * mode="commit": every escape as real copper with commit (a via escape with end_via).

Documented order of a run: plan -> apply (reserve) -> fixed copper -> plane drops ->
snapshot() -> route.  The planner itself changes nothing in the router: it reads the grids
and calls via_ok and the plane what-if check (rt_plane_split) only.  It uses the router's
public calls and the class table; it adds no work to a router that does not use it.

Standard library only; deterministic (no iteration over sets of strings).
"""
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

__all__ = ["EscPad", "Copper", "Part", "PinPlan", "Plan", "plan", "classes_from_router",
           "REASONS", "ESCAPED"]

TOL = 1e-6
BLOCK = 1 << 30

#: the refusal reasons (the text of PinPlan.reason starts with one of these)
REASONS = ("no via site in reach", "blocked by", "series part out of order", "would split")
#: PinPlan.kind of a pin that escaped
ESCAPED = ("exposed_pad", "joined", "series", "lane", "via", "existing")


# -- input -------------------------------------------------------------------------------------
@dataclass
class EscPad:
    """A pad (mm, router grid coordinates).

    pin: its number (unique within the part); net: the router net (0 or None: no net);
    centre: (x, y); size: (w, h), the axis-aligned box of the pad as placed (the exact
    checks use this rectangle, so a round or rounded pad is taken as its box); shape: "rect",
    "roundrect", "oval", "circle", ... (reported only); layers: the router layers it is on;
    nc: a no-connect pin (skipped); ref: the part it belongs to (for other parts' pads and
    series pads)."""
    pin: str
    net: Optional[int]
    centre: Tuple[float, float]
    size: Tuple[float, float]
    shape: str = "rect"
    layers: Tuple[int, ...] = (0,)
    nc: bool = False
    ref: str = ""

    def box(self):
        (x, y), (w, h) = self.centre, self.size
        return (x - w / 2, y - h / 2, x + w / 2, y + h / 2)


@dataclass
class Copper:
    """Existing copper near the part (fixed copper, a previous run's tracks): kind "segment"
    (a to b on layer, width wide) or "via" (at a, width its diameter, drill its hole)."""
    kind: str
    net: int
    a: Tuple[float, float]
    b: Tuple[float, float]
    width: float
    layer: Optional[int] = None
    drill: Optional[float] = None
    label: str = ""


@dataclass
class Part:
    """The planner's input: one part (README "Escape planner").

    ref: the part's reference; pads: its signal pads (EscPad, unique pins; the exposed pad
    goes in exposed); rotation: degrees (a multiple of 90; the pads are given as placed);
    body: (x0, y0, x1, y1) mm, the body outline (None: the box of the pads' inner ends);
    vias_under_body: whether a via may sit on the body (default False);
    exposed: the exposed pad's pieces (EscPad); exposed_nets: the nets that may join it
    (ground); series: {pin: EscPad} the pad of the pin's series part (a resistor or capacitor
    of the same net, ref set) that the pin connects to on its own layer;
    classes: {net: {"track", "clearance", "via_dia", "drill"}} in mm, None the default
    (classes_from_router fills it from a class-mode router; nets missing take the router's
    class or the None entry); fine_pitch: the caller names the part fine-pitch (planned
    whatever its pitch); names: {net: name} for the reports; no_via: nets that may not have a
    via (they get a lane); plane_nets: nets that go to a plane (their via escape is laid whole
    in reserve mode); done: pins already joined by existing copper (reported, not planned);
    others: pads of other parts near this one (EscPad with ref); copper: existing copper near
    it (Copper); rules: {"hole_clearance", "hole_to_hole", "via_pad_dist"} mm (default: the
    router's class rules, else 0.25, 0.25, 0); reach: how far beyond the pad row via sites and
    lanes are looked for, mm."""
    ref: str
    pads: List[EscPad]
    rotation: float = 0.0
    body: Optional[Tuple[float, float, float, float]] = None
    vias_under_body: bool = False
    exposed: List[EscPad] = field(default_factory=list)
    exposed_nets: Tuple[int, ...] = ()
    series: Dict[str, EscPad] = field(default_factory=dict)
    classes: Dict[Optional[int], dict] = field(default_factory=dict)
    fine_pitch: bool = False
    names: Dict[int, str] = field(default_factory=dict)
    no_via: Tuple[int, ...] = ()
    plane_nets: Tuple[int, ...] = ()
    done: Tuple[str, ...] = ()
    others: List[EscPad] = field(default_factory=list)
    copper: List[Copper] = field(default_factory=list)
    rules: dict = field(default_factory=dict)
    reach: float = 1.2


@dataclass
class PinPlan:
    """The plan of one pin.  kind: "skipped" (no net, no-connect, or the part is not
    fine-pitch), "existing" (joined by existing copper), "exposed_pad", "joined" (to the
    same-net neighbour joined_to), "series" (a straight run into target), "lane" (a straight
    run out of the pad row; route_net carries on), "via", or "refused" (reason says why).
    path: the copper's centre line, mm, from the pin's centre; via: (x, y) mm; cells: the grid
    cells of the path [(layer, idx)] (the lane); exits: the layers route_net may carry on on
    from the via (the other route layers, and the links layers whose area holds it, when the
    net may use them); audit: for a refused pin, [(candidate, cause)] the refusal rests on.
    A candidate is a via cell (i, j) or an option kind; a cause is one of ("pad", label, ref,
    net[, segment]) (a via, or a stub segment (x0, y0, x1, y1) mm, too close to that pad or in
    its no-via zone), ("copper", label, net[, segment]), ("body",), ("bounds",),
    ("grid_via", idx, owner) (via_ok refused the cell; owner BLOCK: the no-via plane),
    ("grid_lane", (layer, idx), owner) (a stub cell held by another net), ("split", plane),
    ("taken", pin, what, kind, cell points) (the candidate conflicts with pin's accepted
    escape: what is "via-via", "via-track", "track-track" or "grid")."""
    pin: str
    net: int
    name: str
    side: str
    kind: str
    reason: Optional[str] = None
    detail: str = ""
    layer: int = 0
    path: List[Tuple[float, float]] = field(default_factory=list)
    via: Optional[Tuple[float, float]] = None
    cells: List[Tuple[int, int]] = field(default_factory=list)
    width: float = 0.0
    via_size: Optional[Tuple[float, float]] = None
    exits: Tuple[int, ...] = ()
    target: str = ""
    joined_to: str = ""
    audit: list = field(default_factory=list)

    def row(self):
        """The report row: a plain dict (lists, numbers, strings)."""
        return {"pin": self.pin, "net": self.name, "side": self.side, "kind": self.kind,
                "reason": self.reason, "detail": self.detail,
                "via": None if self.via is None else [round(self.via[0], 4), round(self.via[1], 4)],
                "path": [[round(x, 4), round(y, 4)] for x, y in self.path],
                "exits": list(self.exits), "target": self.target, "joined_to": self.joined_to}


# -- geometry (mm) ---------------------------------------------------------------------------
def _pt_seg(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    L = vx * vx + vy * vy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / L))
    return math.hypot(ax + t * vx - px, ay + t * vy - py)


def _cross(ax, ay, bx, by, cx, cy):
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _seg_seg(a, b):
    ax, ay, bx, by = a
    cx, cy, dx, dy = b
    d1, d2 = _cross(cx, cy, dx, dy, ax, ay), _cross(cx, cy, dx, dy, bx, by)
    d3, d4 = _cross(ax, ay, bx, by, cx, cy), _cross(ax, ay, bx, by, dx, dy)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 and d2 and d3 and d4:
        return 0.0
    return min(_pt_seg(ax, ay, cx, cy, dx, dy), _pt_seg(bx, by, cx, cy, dx, dy),
               _pt_seg(cx, cy, ax, ay, bx, by), _pt_seg(dx, dy, ax, ay, bx, by))


def _pt_rect(px, py, r):
    x0, y0, x1, y1 = r
    return math.hypot(max(x0 - px, 0.0, px - x1), max(y0 - py, 0.0, py - y1))


def _seg_rect(s, r):
    ax, ay, bx, by = s
    x0, y0, x1, y1 = r
    if x0 <= ax <= x1 and y0 <= ay <= y1 or x0 <= bx <= x1 and y0 <= by <= y1:
        return 0.0
    return min(_seg_seg(s, e) for e in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1),
                                         (x0, y1, x0, y0)))


def _segs(pts):
    return [(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]) if a != b]


def _sign(v):
    return (v > 0) - (v < 0)


def _raster(cpts):
    """The cells [(i, j)] of an octilinear polyline through cell points, in order."""
    out = [cpts[0]]
    for (i0, j0), (i1, j1) in zip(cpts, cpts[1:]):
        di, dj = i1 - i0, j1 - j0
        if di and dj and abs(di) != abs(dj):
            raise ValueError("not octilinear: %r -> %r" % ((i0, j0), (i1, j1)))
        n = max(abs(di), abs(dj))
        si, sj = _sign(di), _sign(dj)
        for k in range(1, n + 1):
            out.append((i0 + si * k, j0 + sj * k))
    return out


def classes_from_router(router, nets):
    """{net: {"track", "clearance", "via_dia", "drill"}} of nets, from a class-mode router."""
    ct = router._ct
    if ct is None:
        raise ValueError("classes_from_router: the router has no class table")
    out = {}
    for n in sorted(set(int(x) for x in nets if x)):
        c = ct.cls[router._class_of(n)]
        out[n] = {k: c[k] for k in ("track", "clearance", "via_dia", "drill")}
    return out


# -- the planner -------------------------------------------------------------------------------
class _Opt:
    """One candidate escape of a pin: kind "via", "lane" or "series"; cps: the cell points
    of its centre line (octilinear); cells: its cells; via: the via cell or None."""
    __slots__ = ("kind", "pin", "cps", "cells", "via", "lat", "cost", "segs", "bbox", "vxy",
                 "key", "target")

    def __init__(self, kind, pin, cps, via, lat, cost, G, target=""):
        self.kind, self.pin, self.cps, self.via, self.lat, self.cost = kind, pin, cps, via, lat, cost
        self.cells = _raster(cps)
        pts = [(i * G, j * G) for i, j in cps]
        self.segs = _segs(pts)
        self.vxy = None if via is None else (via[0] * G, via[1] * G)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        self.bbox = (min(xs), min(ys), max(xs), max(ys))
        self.key = (kind, tuple(cps))
        self.target = target


class _Pin:
    __slots__ = ("pad", "net", "name", "side", "o", "a", "lat", "hl", "S", "E", "cls", "g",
                 "near", "opts", "rej", "plan", "layer", "seq")


class Plan:
    """The result of plan(): pins {pin: PinPlan} in the part's pad order, crossings {side:
    count}, pitch, fine_pitch.  report() gives the rows, text() a readable table, apply()
    lays it."""

    def __init__(self, part, pins, pitch, fine, crossings, router_id, notes):
        self.part = part
        self.ref = part.ref
        self.pins = pins
        self.pitch = pitch
        self.fine_pitch = fine
        self.crossings = crossings
        self.notes = notes
        self._rid = router_id
        self.applied = None
        self.via_order = []     # the via pins in the order their plane test accepted them

    def counts(self):
        """{kind: count} over the pins; a refused pin counts under its reason ("blocked by"
        for every blocker)."""
        out = {}
        for p in self.pins.values():
            k = p.kind
            if k == "refused":
                k = next(x for x in REASONS if p.reason.startswith(x))
            out[k] = out.get(k, 0) + 1
        return dict(sorted(out.items()))

    def report(self):
        return {"ref": self.ref, "pitch": self.pitch, "fine_pitch": self.fine_pitch,
                "pins": [p.row() for p in self.pins.values()], "counts": self.counts(),
                "crossings": dict(sorted(self.crossings.items())), "notes": list(self.notes)}

    def text(self):
        lines = ["escape plan of %s: pitch %s mm, %s; %s" % (
            self.ref, "%.3f" % self.pitch if self.pitch else "-",
            "fine-pitch" if self.fine_pitch else "not fine-pitch",
            ", ".join("%s %d" % kv for kv in self.counts().items()))]
        if any(self.crossings.values()):
            lines.append("  series-order crossings: %s" % dict(sorted(self.crossings.items())))
        for p in self.pins.values():
            if p.kind == "skipped":
                continue
            if p.kind == "refused":
                what = "REFUSED: %s%s" % (p.reason, " (%s)" % p.detail if p.detail else "")
            elif p.kind == "via":
                what = "via at (%.3f, %.3f), stub %.2f mm, exits %s" % (
                    p.via[0], p.via[1], _length(p.path), ",".join(map(str, p.exits)) or "-")
            elif p.kind in ("series", "joined", "exposed_pad"):
                what = "%s to %s, %.2f mm" % (p.kind, p.target or p.joined_to, _length(p.path))
            elif p.kind == "lane":
                what = "lane %.2f mm%s" % (_length(p.path), " towards " + p.target if p.target else "")
            else:
                what = p.kind + (": " + p.detail if p.detail else "")
            lines.append("  %s.%s %s [%s]: %s" % (self.ref, p.pin, p.name, p.side, what))
        return "\n".join(lines)

    def pieces_of(self, net):
        """The fixed piece ids apply(mode="reserve") laid for net (to pass to cluster())."""
        if not self.applied:
            return []
        return sorted(pid for pin, pids in self.applied["pieces"].items()
                      if self.pins[pin].net == net for pid in pids)

    def apply(self, router, mode="reserve"):
        """Lay the plan (README "Escape planner").  mode "reserve": vias with add_fixed_via,
        their stubs and the lanes reserved (reserve(cells=..., anchors=[via or lane end
        cell])), the fixed choices and plane nets' escapes with add_fixed_segment.  mode
        "commit": every escape committed as copper (a via escape with end_via=True).
        Returns {"mode", "pieces": {pin: [piece ids]}, "reservations": {pin: rid},
        "committed": [pins]}."""
        if mode not in ("reserve", "commit"):
            raise ValueError("apply: mode %r is not 'reserve' or 'commit'" % (mode,))
        if id(router) != self._rid:
            raise ValueError("apply: the plan was made on another router")
        if self.applied is not None:
            raise ValueError("apply: the plan is laid already (mode %s)" % self.applied["mode"])
        NX = router.NX
        pieces, res, done = {}, {}, []
        plane = set(self.part.plane_nets)
        vias = {}
        if mode == "reserve":               # the vias first, in the order the plane test took them
            for pin in self.via_order + [p.pin for p in self.pins.values() if p.kind == "via"]:
                p = self.pins[pin]
                if p.kind == "via" and pin not in vias:
                    vias[pin] = router.add_fixed_via(p.net, p.via[0], p.via[1], *p.via_size)
        for p in self.pins.values():
            if p.kind not in ("exposed_pad", "joined", "series", "lane", "via"):
                continue
            cells = [(p.layer, j * NX + i) for i, j in p.cells]
            if mode == "commit":
                router.commit(p.net, cells, False, 0, end_via=(p.kind == "via"))
                done.append(p.pin)
                continue
            ids = []
            if p.kind == "via":
                ids.append(vias[p.pin])
            if p.kind in ("exposed_pad", "joined", "series") or (p.kind == "via" and p.net in plane):
                for a, b in zip(p.path, p.path[1:]):
                    if a != b:
                        ids.append(router.add_fixed_segment(p.net, p.layer, a[0], a[1], b[0], b[1],
                                                            p.width))
            else:
                res[p.pin] = router.reserve(p.net, cells=cells, anchors=[cells[-1]])
            if ids:
                pieces[p.pin] = ids
        self.applied = {"mode": mode, "pieces": pieces, "reservations": res, "committed": done}
        return self.applied


def _length(path):
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:]))


def plan(router, part, max_options=40):
    """Plan the escape of part (a Part) on router (README "Escape planner").  Reads the
    router; changes nothing.  Returns a Plan."""
    return _Planner(router, part, max_options).run()


class _Planner:
    def __init__(self, r, part, max_options):
        self.r, self.part = r, part
        self.via_order = []                 # pins whose via was accepted, in that order
        if not isinstance(part, Part):
            raise ValueError("plan: part must be an escape.Part")
        if not part.pads:
            raise ValueError("plan: part %s has no pads" % part.ref)
        rot = float(part.rotation) % 90.0
        if min(rot, 90.0 - rot) > 1e-6:
            raise ValueError("plan: part %s is rotated %g degrees; only multiples of 90 are "
                             "supported" % (part.ref, part.rotation))
        pins = [p.pin for p in part.pads]
        if len(set(pins)) != len(pins):
            raise ValueError("plan: part %s: pins are not unique" % part.ref)
        self.G = r.G
        self.NX, self.NY = r.NX, r.NY
        self.ct = r._ct
        self.maxo = max_options
        ru = dict(self.ct.rules) if self.ct is not None else {"hole_clearance": 0.25,
                                                              "hole_to_hole": 0.25,
                                                              "via_pad_dist": 0.0}
        ru.update(part.rules or {})
        self.ru = ru
        self.notes = []
        self._vcache = {}
        self._claims = {}
        self._compat = {}

    # -- classes ---------------------------------------------------------------------------
    def cls(self, net):
        c = self.part.classes.get(net)
        if c is None and self.ct is not None:
            k = self.ct.cls[self.r._class_of(net)]
            c = {x: k[x] for x in ("track", "clearance", "via_dia", "drill")}
        if c is None:
            c = self.part.classes.get(None)
        if c is None:
            raise ValueError("plan: no class for net %r (Part.classes, or a class-mode router)"
                             % (net,))
        return c

    def gcls(self, net):
        """The grid levels and radii of net: track level, via level, track radii per level."""
        ct, r = self.ct, self.r
        if ct is None:
            return {"level": 0, "vlevel": 1, "rad_track": list(r.r_track), "rad_via": list(r.r_via)}
        c = ct.cls[r._class_of(net)]
        return {"level": c["level"], "vlevel": c["via_level"], "rad_track": list(c["rad_track"]),
                "rad_via": list(c["rad_via"])}

    def name(self, net):
        if not net:
            return "-"
        return self.part.names.get(net, "net %d" % net)

    # -- obstacles -------------------------------------------------------------------------
    def obstacles(self):
        """self.pads: [(box, net, layers, label, ref, clearance)] of every pad (this part's,
        its exposed pad, the others) and self.cu: [(Copper, clearance)]."""
        part = self.part
        out = []
        for p in list(part.pads) + list(part.exposed):
            out.append((p.box(), p.net or 0, tuple(p.layers), "%s.%s" % (part.ref, p.pin),
                        part.ref, self._clr(p.net)))
        for p in part.others:
            out.append((p.box(), p.net or 0, tuple(p.layers), "%s.%s" % (p.ref, p.pin), p.ref,
                        self._clr(p.net)))
        self.pads = out
        self.cu = [(c, self._clr(c.net)) for c in part.copper]
        self.cmax = max([x[5] for x in out] + [x[1] for x in self.cu] + [0.0])
        self._scache = {}

    def _clr(self, net):
        try:
            return self.cls(net)["clearance"] if net else self.cls(None)["clearance"]
        except ValueError:
            return 0.0 if self.ct is None else self.ct.cls[self.ct.default]["clearance"]

    # -- run -------------------------------------------------------------------------------
    def run(self):
        part, r, G = self.part, self.r, self.G
        self.obstacles()
        sig = [p for p in part.pads]
        if part.body is not None:
            bx0, by0, bx1, by1 = part.body
            cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        else:
            cx = sum(p.centre[0] for p in sig) / len(sig)
            cy = sum(p.centre[1] for p in sig) / len(sig)
        self.cx, self.cy = cx, cy
        pins, sides = [], {}
        for seq, pad in enumerate(sig):
            q = _Pin()
            q.pad, q.seq = pad, seq
            q.net = int(pad.net or 0)
            q.name = self.name(q.net)
            w, h = pad.size
            dx, dy = pad.centre[0] - cx, pad.centre[1] - cy
            horiz = w > h + 1e-9 or (abs(w - h) <= 1e-9 and abs(dx) >= abs(dy))
            if horiz:
                q.o, q.a = (_sign(dx) or 1, 0), (0, 1)
                q.side = "R" if q.o[0] > 0 else "L"
                q.hl = w / 2
            else:
                q.o, q.a = (0, _sign(dy) or 1), (1, 0)
                q.side = "B" if q.o[1] > 0 else "T"
                q.hl = h / 2
            q.lat = pad.centre[0] * q.a[0] + pad.centre[1] * q.a[1]
            q.layer = pad.layers[0]
            q.plan = None
            q.opts, q.rej = [], []
            pins.append(q)
            sides.setdefault(q.side, []).append(q)
        for s in sides.values():
            s.sort(key=lambda q: (q.lat, q.seq))
        self.sides = sides
        # pitch: the smallest centre spacing of neighbours on a side
        pitch = None
        for s in sides.values():
            for a, b in zip(s, s[1:]):
                d = abs(b.lat - a.lat)
                if d > TOL and (pitch is None or d < pitch):
                    pitch = d
        live = [q for q in pins if q.net and not q.pad.nc]
        fine = bool(part.fine_pitch)
        if not fine and pitch is not None:
            for q in live:
                c = self.cls(q.net)
                if pitch < 2 * (c["track"] + c["clearance"]) - TOL:
                    fine = True
                    break
        out = {}
        for q in pins:
            q.plan = PinPlan(q.pad.pin, q.net, q.name, q.side, "skipped", layer=q.layer)
            if not q.net:
                q.plan.detail = "no net"
            elif q.pad.nc:
                q.plan.detail = "no-connect"
            elif q.pad.pin in part.done:
                q.plan.kind, q.plan.detail = "existing", "joined by existing copper"
            elif not fine:
                c = self.cls(q.net)
                q.plan.detail = "not fine-pitch: pitch %.3f mm >= 2 x (track + clearance) = %.3f mm" % (
                    pitch or 0.0, 2 * (c["track"] + c["clearance"]))
            out[q.pad.pin] = q.plan
        crossings = {}
        if fine:
            todo = [q for q in live if q.plan.kind == "skipped"]
            for q in todo:
                c = self.cls(q.net)
                q.cls, q.g = c, self.gcls(q.net)
                q.plan.width = c["track"]
                q.S = (int(round(q.pad.centre[0] / G)), int(round(q.pad.centre[1] / G)))
                ke = int(math.ceil(q.hl / G - 1e-6))
                q.E = (q.S[0] + q.o[0] * ke, q.S[1] + q.o[1] * ke)
                q.near = self.near(q)
            todo = [q for q in todo if not self.exposed(q)]
            todo = self.joins(todo)
            crossings = self.series_order(todo)
            for q in todo:
                self.options(q)
            self.assign(todo)
        pl = Plan(part, out, pitch, fine, crossings, id(r), self.notes)
        pl.via_order = list(self.via_order)
        return pl

    def near(self, q):
        """The pads and copper within reach of pin q."""
        m = self.part.reach + 2.0
        x, y = q.pad.centre
        pads = [p for p in self.pads if p[0][0] - m < x < p[0][2] + m and p[0][1] - m < y < p[0][3] + m]
        cu = [(c, cl) for c, cl in self.cu
              if min(c.a[0], c.b[0]) - m < x < max(c.a[0], c.b[0]) + m and
              min(c.a[1], c.b[1]) - m < y < max(c.a[1], c.b[1]) + m]
        return pads, cu

    # -- fixed choices ---------------------------------------------------------------------
    def exposed(self, q):
        """A pin of an exposed-pad net straight into the exposed pad (inwards on its axis)."""
        part = self.part
        if not part.exposed or q.net not in part.exposed_nets:
            return False
        x, y = q.pad.centre
        best = None
        for e in part.exposed:
            if e.net != q.net:
                continue
            x0, y0, x1, y1 = e.box()
            if q.o[0]:                      # horizontal pin: inwards along x
                if not y0 <= y <= y1:
                    continue
                tx = x1 if q.o[0] < 0 else x0
                d = (tx - x) * -q.o[0]
                pt = (tx, y)
            else:
                if not x0 <= x <= x1:
                    continue
                ty = y1 if q.o[1] < 0 else y0
                d = (ty - y) * -q.o[1]
                pt = (x, ty)
            if d > 0 and (best is None or d < best[0]):
                best = (d, pt, e)
        if best is None:
            return False
        d, pt, e = best
        G = self.G
        # the cells: from the pin's cell inwards to the first cell inside the exposed pad
        n = int(math.ceil(d / G - 1e-6))
        k = 0
        while k < n and not self._in_box(q.S[0] - q.o[0] * k, q.S[1] - q.o[1] * k, e.box()):
            k += 1
        cps = [q.S, (q.S[0] - q.o[0] * k, q.S[1] - q.o[1] * k)]
        # the copper ends on the first cell centre inside the exposed pad (on the pad, not on
        # its edge, so that the connection is plain to KiCad too)
        path = [tuple(q.pad.centre), (cps[1][0] * G, cps[1][1] * G)]
        if q.o[0]:
            path[1] = (path[1][0], pt[1])
        else:
            path[1] = (pt[0], path[1][1])
        bad = self.seg_exact(_segs(path), q.layer, q.net, q.cls["track"], q.cls["clearance"], q.near) or \
            self.lane_grid(_raster(cps), q)
        if bad:
            q.rej.append(("exposed pad", bad))
            return False
        self.fix(q, "exposed_pad", path, _raster(cps), target="%s.%s" % (part.ref, e.pin))
        return True

    def _in_box(self, i, j, b):
        G = self.G
        return b[0] - TOL <= i * G <= b[2] + TOL and b[1] - TOL <= j * G <= b[3] + TOL

    def fix(self, q, kind, path, cells, target="", joined=""):
        p = q.plan
        p.kind, p.path, p.cells, p.target, p.joined_to = kind, path, cells, target, joined
        p.detail = ""

    def joins(self, todo):
        """Same-net neighbours on a side joined along the row: the first of each run of
        neighbours keeps its escape, the others join it.  Returns the pins left to plan."""
        left = {id(q) for q in todo}
        out = []
        for s in sorted(self.sides):
            row = [q for q in self.sides[s] if id(q) in left]
            allrow = self.sides[s]
            k = 0
            while k < len(row):
                q = row[k]
                out.append(q)
                lead = q
                k += 1
                while k < len(row):
                    nq = row[k]
                    ia, ib = allrow.index(lead), allrow.index(nq)
                    if nq.net != lead.net or ib != ia + 1:
                        break
                    path = [tuple(lead.pad.centre), tuple(nq.pad.centre)]
                    bad = None
                    if abs(lead.pad.centre[0] * q.o[0] + lead.pad.centre[1] * q.o[1] -
                           nq.pad.centre[0] * q.o[0] - nq.pad.centre[1] * q.o[1]) > TOL:
                        bad = ("row", "not in line")
                    try:
                        cells = _raster([nq.S, lead.S])
                    except ValueError:
                        bad = ("row", "not in line")
                    if bad is None:
                        bad = self.seg_exact(_segs(path), nq.layer, nq.net, nq.cls["track"],
                                             nq.cls["clearance"], nq.near) or self.lane_grid(cells, nq)
                    if bad:
                        nq.rej.append(("join", bad))
                        break
                    self.fix(nq, "joined", [tuple(nq.pad.centre), tuple(lead.pad.centre)], cells,
                             joined=lead.pad.pin)
                    lead = nq
                    k += 1
        return out

    def series_order(self, todo):
        """Per side, the pins with a series part (and no other planned escape) in pin order:
        those whose series pads do not keep that order (outside a longest order-keeping
        subsequence) lose the series option.  Returns {side: crossing pairs}."""
        part = self.part
        crossings = {}
        self.out_of_order = set()
        for s in sorted(self.sides):
            row = [q for q in self.sides[s] if q in todo and q.pad.pin in part.series]
            if not row:
                continue
            key = [part.series[q.pad.pin].centre[0] * q.a[0] + part.series[q.pad.pin].centre[1] * q.a[1]
                   for q in row]
            n = len(row)
            crossings[s] = sum(1 for i in range(n) for j in range(i + 1, n) if key[j] < key[i] - TOL)
            # longest strictly increasing subsequence (first by index on ties: deterministic)
            best = [1] * n
            prev = [-1] * n
            for j in range(n):
                for i in range(j):
                    if key[i] < key[j] - TOL and best[i] + 1 > best[j]:
                        best[j], prev[j] = best[i] + 1, i
            k = max(range(n), key=lambda t: (best[t], -t))
            keep = set()
            while k >= 0:
                keep.add(k)
                k = prev[k]
            for t, q in enumerate(row):
                if t not in keep:
                    self.out_of_order.add(id(q))
        return crossings

    # -- checks ----------------------------------------------------------------------------
    def via_exact(self, vx, vy, net, c, near):
        """None if a via of class c of net at (vx, vy) keeps every exact rule, else the
        cause: ("pad", label, ref, net), ("copper", label, net), ("body",)."""
        ru = self.ru
        dia, drill, cl = c["via_dia"], c["drill"], c["clearance"]
        zone = max(dia / 2, drill / 2 + ru["hole_clearance"])
        pads, cu = near
        for box, pn, layers, label, ref, cp in pads:
            d = _pt_rect(vx, vy, box)
            if d < zone - TOL:
                return ("pad", label, ref, pn)
            if pn != net and (d < dia / 2 + max(cl, cp) - TOL or
                              d < dia / 2 + ru["via_pad_dist"] - TOL or
                              d < drill / 2 + ru["hole_clearance"] - TOL):
                return ("pad", label, ref, pn)
        for o, co in cu:
            if o.kind == "via":
                d = math.hypot(vx - o.a[0], vy - o.a[1])
                if d < drill / 2 + o.drill / 2 + ru["hole_to_hole"] - TOL:
                    return ("copper", o.label, o.net)
                if o.net != net and (d < dia / 2 + o.width / 2 + max(cl, co) - TOL or
                                     d < drill / 2 + ru["hole_clearance"] + o.width / 2 - TOL or
                                     d < o.drill / 2 + ru["hole_clearance"] + dia / 2 - TOL):
                    return ("copper", o.label, o.net)
            elif o.net != net:
                d = _pt_seg(vx, vy, o.a[0], o.a[1], o.b[0], o.b[1])
                if d < o.width / 2 + dia / 2 + max(cl, co) - TOL or \
                        d < o.width / 2 + drill / 2 + ru["hole_clearance"] - TOL:
                    return ("copper", o.label, o.net)
        b = self.part.body
        if b is not None and not self.part.vias_under_body and _pt_rect(vx, vy, b) < dia / 2 - TOL:
            return ("body",)
        return None

    def seg_cached(self, cps, q):
        """seg_exact of the octilinear cell polyline cps of pin q, one segment at a time,
        cached (the options of a pin share most of their segments)."""
        G = self.G
        for a, b in zip(cps, cps[1:]):
            if a == b:
                continue
            k = (a, b, q.net, q.layer)
            got = self._scache.get(k, 0)
            if got == 0:
                got = self._scache[k] = self.seg_exact(
                    [(a[0] * G, a[1] * G, b[0] * G, b[1] * G)], q.layer, q.net, q.cls["track"],
                    q.cls["clearance"], q.near)
            if got is not None:
                return got
        return None

    def seg_exact(self, segs, layer, net, w, cl, near):
        """None if track segments (of width w, clearance cl, of net on layer) keep every exact
        rule, else the cause."""
        ru = self.ru
        pads, cu = near
        for s in segs:
            m = w / 2 + self.cmax + 0.01
            sx0, sx1 = min(s[0], s[2]) - m, max(s[0], s[2]) + m
            sy0, sy1 = min(s[1], s[3]) - m, max(s[1], s[3]) + m
            for box, pn, layers, label, ref, cp in pads:
                if box[0] > sx1 or box[2] < sx0 or box[1] > sy1 or box[3] < sy0:
                    continue
                if pn != net and layer in layers and _seg_rect(s, box) < w / 2 + max(cl, cp) - TOL:
                    return ("pad", label, ref, pn, s)
            for o, co in cu:
                if o.net == net:
                    continue
                if o.kind == "via":
                    d = _pt_seg(o.a[0], o.a[1], *s)
                    if d < w / 2 + o.width / 2 + max(cl, co) - TOL or \
                            d < w / 2 + o.drill / 2 + ru["hole_clearance"] - TOL:
                        return ("copper", o.label, o.net, s)
                elif o.layer == layer and \
                        _seg_seg(s, (o.a[0], o.a[1], o.b[0], o.b[1])) < w / 2 + o.width / 2 + max(cl, co) - TOL:
                    return ("copper", o.label, o.net, s)
        return None

    def lane_grid(self, cells, q):
        """None if every cell is free for q's net on its track level (0 or the net), else
        ("grid_lane", (layer, idx), owner value)."""
        r, NX = self.r, self.NX
        g = r._grid[q.g["level"]][q.layer]
        for i, j in cells:
            if not (0 <= i < NX and 0 <= j < self.NY):
                return ("bounds",)
            v = g[j * NX + i]
            if v != 0 and v != q.net:
                return ("grid_lane", (q.layer, j * NX + i), v)
        return None

    def via_grid(self, i, j, q):
        """None if the router's via_ok allows a via of q's net at (i, j), else
        ("grid_via", idx, owner value), the value BLOCK when the via level is free and the
        no-via plane holds the cell."""
        r = self.r
        if not (0 <= i < self.NX and 0 <= j < self.NY):
            return ("bounds",)
        idx = j * self.NX + i
        if r.via_ok(idx, q.net):
            return None
        vl = q.g["vlevel"]
        for layer in range(r.NL):
            v = r._grid[vl][layer][idx]
            if v != 0 and v != q.net:
                return ("grid_via", idx, v)
        return ("grid_via", idx, BLOCK)

    # -- options ---------------------------------------------------------------------------
    def options(self, q):
        """q.opts: the pin's candidate escapes (series straight, lane, vias), feasible
        exactly and on the grid, cheapest first, at most max_options vias; q.rej: the causes
        of the rejected candidates."""
        part, G = self.part, self.G
        reach = int(math.ceil(part.reach / G - 1e-6))
        opts = []
        ser = part.series.get(q.pad.pin)
        ooo = id(q) in self.out_of_order
        if ser is not None and not ooo:
            # its series part: straight in, else a lane towards it
            o = self.series_opt(q, ser, reach) or self.lane_opt(q, reach, ser)
            if o is not None:
                opts.append(o)
        elif ser is None and q.net in part.no_via:
            o = self.lane_opt(q, reach, None)
            if o is not None:
                opts.append(o)
        # (a series part out of order: only a via can take the pin past its neighbours' runs)
        if q.net not in part.no_via:
            opts += self.via_opts(q, reach)
        q.opts = opts

    def series_opt(self, q, ser, reach):
        """A straight run on q's axis into its series pad, if the pad lies across the axis."""
        G = self.G
        x0, y0, x1, y1 = ser.box()
        w = q.cls["track"]
        if q.o[0]:
            lo, hi, c = y0, y1, q.S[1] * G
        else:
            lo, hi, c = x0, x1, q.S[0] * G
        if not (lo + w / 2 - TOL <= c <= hi - w / 2 + TOL):
            q.rej.append(("series", ("not straight", "%s.%s" % (ser.ref, ser.pin))))
            return None
        # the first cell inside the series pad, outwards from E
        for m in range(0, 4 * reach + 1):
            i, j = q.E[0] + q.o[0] * m, q.E[1] + q.o[1] * m
            if self._in_box(i, j, (x0, y0, x1, y1)):
                break
        else:
            q.rej.append(("series", ("out of reach", "%s.%s" % (ser.ref, ser.pin))))
            return None
        cps = [q.S, (i, j)]
        o = _Opt("series", q, cps, None, q.lat, 0.0, G, target="%s.%s" % (ser.ref, ser.pin))
        pts = [tuple(q.pad.centre), (i * G, j * G)]
        bad = self.seg_exact(_segs(pts), q.layer, q.net, w, q.cls["clearance"], q.near) or \
            self.lane_grid(o.cells, q)
        if bad:
            q.rej.append(("series", bad))
            return None
        return o

    def lane_opt(self, q, reach, ser):
        """A straight lane out of the pad row, as long as it is free (up to reach, or to the
        series pad), at least past the pad's end by one cell."""
        G = self.G
        w, cl = q.cls["track"], q.cls["clearance"]
        top = reach
        if ser is not None:
            sx, sy = ser.centre
            depth = ((sx - q.E[0] * G) * q.o[0] + (sy - q.E[1] * G) * q.o[1]) - \
                (ser.size[0] if q.o[0] else ser.size[1]) / 2
            top = max(1, min(reach, int(depth / G)))
        last = None
        for m in range(1, top + 1):
            end = (q.E[0] + q.o[0] * m, q.E[1] + q.o[1] * m)
            cps = [q.S, end]
            pts = [(q.S[0] * G, q.S[1] * G), (end[0] * G, end[1] * G)]
            bad = self.seg_exact(_segs(pts), q.layer, q.net, w, cl, q.near) or \
                self.lane_grid(_raster(cps), q)
            if bad:
                if last is None:
                    q.rej.append(("lane", bad))
                break
            last = cps
        if last is None:
            return None
        return _Opt("lane", q, last, None, q.lat, 0.5, G,
                    target="" if ser is None else "%s.%s" % (ser.ref, ser.pin))

    def via_opts(self, q, reach):
        G = self.G
        c = q.cls
        row = max(1, int(round(0.1 / G)))
        found = []
        seen = set()
        for m in range(1, reach + 1):
            if m % row and m != 1:
                continue
            for l in range(-min(m, reach), min(m, reach) + 1):
                vi = q.E[0] + q.o[0] * m + q.a[0] * l
                vj = q.E[1] + q.o[1] * m + q.a[1] * l
                ck = (vi, vj, q.net)
                if ck not in self._vcache:
                    vx, vy = vi * G, vj * G
                    bad = self.via_exact(vx, vy, q.net, c, q.near) or self.via_grid(vi, vj, q)
                    self._vcache[ck] = bad
                bad = self._vcache[ck]
                if bad:
                    q.rej.append(((vi, vj), bad))
                    continue
                al = abs(l)
                shapes = []
                d1 = (q.E[0] + q.o[0] * al + q.a[0] * l, q.E[1] + q.o[1] * al + q.a[1] * l)
                shapes.append([q.S, q.E, d1, (vi, vj)])
                if l:
                    d2 = (q.E[0] + q.o[0] * (m - al), q.E[1] + q.o[1] * (m - al))
                    shapes.append([q.S, d2, (vi, vj)])
                for cps in shapes:
                    cps = [p for k, p in enumerate(cps) if k == 0 or p != cps[k - 1]]
                    key = tuple(cps)
                    if key in seen:
                        continue
                    seen.add(key)
                    cost = (m - al) * G + al * G * math.sqrt(2) + 1.0 + (0.05 if len(cps) > 3 else 0.0)
                    o = _Opt("via", q, cps, (vi, vj), (vi * q.a[0] + vj * q.a[1]) * G, cost, G)
                    bad = self.lane_grid(o.cells, q) or self.seg_cached(cps, q)
                    if bad:
                        q.rej.append(((vi, vj), bad))
                        continue
                    found.append(o)
        found.sort(key=lambda o: (o.cost, o.key))
        # at most max_options, spread over the lateral positions (the nearest of each first)
        by_lat, picked = {}, []
        for o in found:
            k = o.via[0] * q.a[0] + o.via[1] * q.a[1]
            by_lat.setdefault(k, []).append(o)
        rank = 0
        while len(picked) < self.maxo and any(len(v) > rank for v in by_lat.values()):
            for k in sorted(by_lat, key=lambda k: (by_lat[k][0].cost, k)):
                if len(by_lat[k]) > rank and len(picked) < self.maxo:
                    picked.append(by_lat[k][rank])
            rank += 1
        picked.sort(key=lambda o: (o.cost, o.key))
        return picked

    # -- pair compatibility ----------------------------------------------------------------
    def _pattern(self, s_nm, es):
        """The cell offsets (dx, dy) that fixed copper at a cell centre claims for claim
        distance s_nm (gridrouter.fixed_cells, the router's own rasterisation, on a small
        grid around the point): the same for every cell, so computed once."""
        key = (s_nm, es)
        got = self._claims.get(key)
        if got is None:
            import gridrouter
            gn = gridrouter._nm(self.G)
            R = s_nm // gn + 4
            n = 2 * R + 1
            a = (R * gn, R * gn)
            cells = gridrouter.fixed_cells(a, a, [s_nm], gn, n, n, es)[s_nm]
            got = self._claims[key] = frozenset((c % n - R, c // n - R) for c in cells)
        return got

    def via_claims(self, pin, lev):
        """The offsets a via of pin's net claims on level lev: as add_fixed_via lays it
        (exact) and as add_via lays it (the disc of the class's via radius), together."""
        key = ("via", pin.net, lev)
        got = self._claims.get(key)
        if got is None:
            import gridrouter
            c = pin.cls
            dl, _, _ = self.r._fixed_dists("via", pin.net, c["via_dia"], c["drill"])
            es = self.ct is not None and self.ct.edge_safe
            got = set(self._pattern(dl[lev], es))
            got.update(gridrouter.disc(pin.g["rad_via"][lev]))
            got = self._claims[key] = frozenset(got)
        return got

    def compat(self, a, b):
        """True if escapes a and b (of different pins) can both be laid: exact clearances
        (via-via with the hole rules, via-track, track-track) and on the grid (neither's lane
        under the other's via claims or its reserved corridor)."""
        if a.pin is b.pin:
            return False
        k = (id(a), id(b))
        got = self._compat.get(k)
        if got is None:
            got = self._compat[k] = self._compat[(id(b), id(a))] = self.conflict(a, b) is None
        return got

    def conflict(self, a, b):
        """None, or what a and b conflict on: "via-via", "via-track", "track-track",
        "grid"."""
        m = 1.5
        if a.bbox[0] - m > b.bbox[2] or b.bbox[0] - m > a.bbox[2] or \
                a.bbox[1] - m > b.bbox[3] or b.bbox[1] - m > a.bbox[3]:
            return None
        ru = self.ru
        pa, pb = a.pin, b.pin
        ca, cb = pa.cls, pb.cls
        same = pa.net == pb.net
        cl = max(ca["clearance"], cb["clearance"])
        if a.vxy and b.vxy:
            d = math.hypot(a.vxy[0] - b.vxy[0], a.vxy[1] - b.vxy[1])
            if d < ca["drill"] / 2 + cb["drill"] / 2 + ru["hole_to_hole"] - TOL:
                return "via-via"
            if not same and (d < ca["via_dia"] / 2 + cb["via_dia"] / 2 + cl - TOL or
                             d < ca["drill"] / 2 + ru["hole_clearance"] + cb["via_dia"] / 2 - TOL or
                             d < cb["drill"] / 2 + ru["hole_clearance"] + ca["via_dia"] / 2 - TOL):
                return "via-via"
        if same:
            return None
        for x, y, cx, cy in ((a, b, ca, cb), (b, a, cb, ca)):
            if x.vxy is None:
                continue
            for s in y.segs:
                d = _pt_seg(x.vxy[0], x.vxy[1], *s)
                if d < cy["track"] / 2 + cx["via_dia"] / 2 + cl - TOL or \
                        d < cy["track"] / 2 + cx["drill"] / 2 + ru["hole_clearance"] - TOL:
                    return "via-track"
        if pa.layer == pb.layer:
            for s in a.segs:
                for t in b.segs:
                    if _seg_seg(s, t) < ca["track"] / 2 + cb["track"] / 2 + cl - TOL:
                        return "track-track"
        # the grid: each lane must stay out of the other's via claims and reserved corridor
        for x, y in ((a, b), (b, a)):
            lev = y.pin.g["level"]
            if x.via is not None:
                claims = self.via_claims(x.pin, lev)
                vi, vj = x.via
                if any((i - vi, j - vj) in claims for i, j in y.cells):
                    return "grid"
            if x.pin.layer == y.pin.layer:
                rr = x.pin.g["rad_track"][lev]
                lim = rr * rr + rr
                # the cells lie on the centre lines: closer cells than the lines cannot be
                dmin = min(_seg_seg(s, t) for s in _segs(x.cps) for t in _segs(y.cps)) \
                    if len(x.cps) > 1 and len(y.cps) > 1 else 0.0
                if dmin * dmin > lim:
                    continue
                for i, j in y.cells:
                    for p, q in x.cells:
                        if (p - i) * (p - i) + (q - j) * (q - j) <= lim:
                            return "grid"
        return None

    # -- assignment ------------------------------------------------------------------------
    def assign(self, todo):
        """Per side, the order-preserving programme over the pins' options; then every
        chosen escape checked against all those accepted before it (all sides) and against
        the planes, cumulatively; a pin whose escape fails takes its next option, else is
        refused."""
        chosen = {}
        for s in sorted(self.sides):
            row = [q for q in self.sides[s] if q in todo]
            if row:
                chosen.update(self.dp(row))
        accepted = []                       # options, in order
        self.cuts = None
        for s in sorted(self.sides):
            row = [q for q in self.sides[s] if q in todo]
            prev_lat = None
            for t, q in enumerate(row):
                want = chosen.get(id(q))
                nxt = None
                for q2 in row[t + 1:]:
                    if chosen.get(id(q2)) is not None:
                        nxt = chosen[id(q2)].lat
                        break
                order = [want] if want is not None else []
                order += [o for o in q.opts if o is not want and
                          (prev_lat is None or o.lat > prev_lat + TOL) and
                          (nxt is None or o.lat < nxt - TOL)]
                got, split, taken = None, None, []
                for o in order:
                    bad = None
                    for x in accepted:
                        what = self.conflict(o, x)
                        if what is not None:
                            bad = (x.pin.pad.pin, what)
                            break
                    if bad:
                        taken.append((o, bad))
                        continue
                    sp = self.plane_check(o)
                    if sp is not None:
                        split = split or sp
                        q.rej.append((o.via, ("split", sp)))
                        continue
                    got = o
                    break
                if got is not None:
                    accepted.append(got)
                    prev_lat = got.lat
                    self.take(q, got)
                    if got.via is not None:
                        self.commit_cuts(got)
                        self.via_order.append(q.pad.pin)
                else:
                    self.refuse(q, split, taken)

    def dp(self, row):
        """{id(pin): option} maximising the escaped pins, then the shortest stubs, with the
        options' lateral positions strictly increasing along the row and every two
        consecutive escapes compatible."""
        K = 60
        # a state: (score (n, -cost), last option or None, trail)
        states = [((0, 0.0), None, None)]
        for q in row:
            new = {}
            for o in q.opts:
                best = None
                for sc, last, trail in states:
                    if last is not None and not (last.lat < o.lat - TOL and self.compat(last, o)):
                        continue
                    s2 = (sc[0] + 1, sc[1] - o.cost)
                    if best is None or s2 > best[0]:
                        best = (s2, o, (id(q), o, trail))
                if best is not None:
                    new[id(o)] = best
            for st in states:               # q left out: the state carries on
                key = id(st[1]) if st[1] is not None else 0
                if key not in new or st[0] > new[key][0]:
                    new[key] = st
            states = sorted(new.values(), key=lambda s: (s[0], -(s[1].lat if s[1] else 0.0)),
                            reverse=True)[:K]
        best = max(states, key=lambda s: s[0])
        out = {}
        trail = best[2]
        while trail is not None:
            out[trail[0]] = trail[1]
            trail = trail[2]
        return out

    def plane_cuts(self, o):
        """{plane index: (cells, radii)} that the via of option o cuts in each plane of
        another net: the exact cut of a fixed via and the disc of a router via."""
        r = self.r
        lk = r._lk
        if lk is None or not lk.planes:
            return {}
        import gridrouter
        c = o.pin.cls
        kc = r._class_of(o.pin.net) if self.ct is not None else None
        vi, vj = o.via
        NX, NY = self.NX, self.NY
        out = {}
        for pl in lk.planes:
            if pl["net"] == o.pin.net:
                continue
            cl = pl["pad"][kc]
            ap = pl["antipad"]
            ap = ap.get(kc) if isinstance(ap, dict) else ap
            s = max(c["via_dia"] / 2 + cl, ap or 0.0)
            if self.ct is not None:
                s = max(s, c["drill"] / 2 + self.ct.rules["hole_clearance"])
            pat = self._pattern(gridrouter._nm(s), False)
            cells = sorted((vj + dy) * NX + vi + dx for dx, dy in pat
                           if 0 <= vi + dx < NX and 0 <= vj + dy < NY)
            out[pl["p"]] = (cells + [vj * NX + vi], [0] * len(cells) + [r._cut_via_r(pl, kc)])
        return out

    def plane_check(self, o):
        """None, or the plane ("In1.Cu (GND)") that the via of o would split together with
        the vias accepted before it."""
        if o.via is None:
            return None
        r = self.r
        cuts = self.plane_cuts(o)
        if not cuts:
            return None
        if self.cuts is None:
            self.cuts = {}
        for pl in r._lk.planes:
            if pl["p"] not in cuts:
                continue
            ci, cr = self.cuts.get(pl["p"], ([], []))
            ni, nr = cuts[pl["p"]]
            # against the plane with the vias accepted before it (not the plane alone: a via
            # that takes a piece away could hide a later via's split from the count).  The
            # exact cuts (what apply "reserve" lays) and the router discs (what "commit" lays)
            # are tested apart: together, a disc that takes a small piece away could hide the
            # split of the exact cut, as it did on KA-1
            for keep in (lambda rr: rr == 0, lambda rr: rr != 0):
                bi = [c for c, rr in zip(ci, cr) if keep(rr)]
                br = [rr for rr in cr if keep(rr)]
                ai = [c for c, rr in zip(ni, nr) if keep(rr)]
                ar = [rr for rr in nr if keep(rr)]
                if not ai:
                    continue
                split, _ = r._plane_test(pl, bi + ai, br + ar, base=len(bi))
                if split:
                    return "%s (%s)" % (r.layer_names[pl["layer"]], self.name(pl["net"]))
        return None

    def commit_cuts(self, o):
        cuts = self.plane_cuts(o)
        if self.cuts is None:
            self.cuts = {}
        for p, (ni, nr) in cuts.items():
            ci, cr = self.cuts.setdefault(p, ([], []))
            ci.extend(ni)
            cr.extend(nr)

    def take(self, q, o):
        G, p = self.G, q.plan
        pts = [(i * G, j * G) for i, j in o.cps]
        path = [tuple(q.pad.centre)] + [x for x in pts if x != tuple(q.pad.centre)]
        if o.kind == "series":
            ser = self.part.series[q.pad.pin]
            path = [tuple(q.pad.centre), pts[-1]]
            self.fix(q, "series", path, o.cells, target=o.target)
            return
        self.fix(q, o.kind, path, o.cells, target=o.target)
        if o.kind == "via":
            p.via = (o.via[0] * G, o.via[1] * G)
            p.via_size = (q.cls["via_dia"], q.cls["drill"])
            p.exits = self.exits(q, o.via)

    def exits(self, q, via):
        """The layers route_net may carry on on from a via at cell via: every other route
        layer, and each links layer whose area holds it when the net may use links."""
        r = self.r
        out = []
        idx = via[1] * self.NX + via[0]
        lk = r._lk
        use = r.net_settings(q.net).get("use_links", True)
        for layer in range(r.NL):
            if layer == q.layer:
                continue
            mode = r.layer_modes[layer]
            if mode == "route":
                out.append(layer)
            elif mode == "links" and use and lk is not None and layer in lk.area and lk.area[layer][idx]:
                out.append(layer)
        return tuple(out)

    def refuse(self, q, split, taken):
        """q gets no escape: the reason from what its candidates met (README "Escape
        planner"): a plane every site left would split; a series part out of order (when that
        took away the pin's own way and no via site was left); sites all taken by the
        escapes accepted before it, or no site at all ("no via site in reach"); else the part
        or net that blocked most of its candidates ("blocked by")."""
        p = q.plan
        p.kind = "refused"
        p.audit = [(cand, cause) for cand, cause in q.rej] + \
            [((o.via if o.via else o.kind), ("taken", pin, what, o.kind, tuple(o.cps)))
             for o, (pin, what) in taken]
        ser = self.part.series.get(q.pad.pin)
        pins = sorted({pin for _, (pin, _) in taken}, key=lambda s: (len(s), s))
        if split is not None:
            p.reason = "would split %s" % split
            p.detail = "every via site left would split it" + (
                "; the others are taken by the escapes of %s" % ", ".join(
                    "%s.%s" % (self.part.ref, x) for x in pins) if pins else "")
            return
        if id(q) in self.out_of_order:
            p.reason = "series part out of order"
            p.detail = "%s.%s is out of the pin order of its side (a straight run or lane " \
                "would cross a neighbour's), and no via site is left" % (ser.ref, ser.pin)
            return
        if taken:
            p.reason = "no via site in reach"
            p.detail = "the sites in reach are taken by the escapes of %s" % ", ".join(
                "%s.%s" % (self.part.ref, x) for x in pins)
            return
        # every candidate was rejected on its own: by whom (not the part's own pads)
        tally = {}
        for cand, cause in q.rej:
            who = self.blocker(cause, cand)
            if who:
                tally[who] = tally.get(who, 0) + 1
        if tally:
            who = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            p.reason = "blocked by %s" % who
            p.detail = "%d of %d candidates blocked by it" % (tally[who], len(q.rej))
            return
        p.reason = "no via site in reach"
        p.detail = "%d candidates within %.2f mm, none clear of %s's own pads, the body, the " \
            "edge and the no-via zones" % (len(q.rej), self.part.reach, self.part.ref)

    def blocker(self, cause, cand):
        """The part or net (text) that a candidate's rejection names, None for the part's own
        pads, its body, the grid's edge and no-via zones: another part's pad (its ref);
        existing copper ("net <name>"); a grid cell held by a net, named by the part whose pad
        of that net lies nearest it (within 1 mm), else "net <name>"."""
        own = self.part.ref
        if cause[0] == "pad":
            return None if cause[2] == own else cause[2]
        if cause[0] == "copper":
            return "net " + self.name(cause[2])
        if cause[0] in ("grid_via", "grid_lane"):
            v = cause[2]
            if v == BLOCK or v == 0:
                return None
            idx = cause[1][1] if cause[0] == "grid_lane" else cause[1]
            x, y = (idx % self.NX) * self.G, (idx // self.NX) * self.G
            best = None
            for box, pn, layers, label, ref, cp in self.pads:
                if pn == v:
                    d = _pt_rect(x, y, box)
                    if d < 1.0 and (best is None or (d, ref) < best):
                        best = (d, ref)
            if best is not None:
                return None if best[1] == own else best[1]
            return "net " + self.name(v)
        return None
