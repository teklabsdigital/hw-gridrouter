"""Pure-Python oracle for rt_search_ml: tests/ref_router.py generalised to N layers and L levels.

A copy of ref_router.py (the frozen oracle, which is not edited) with every change marked
"[ml]".  The heap tuple stays (f, d, layer, idx, dir).  The generalisations:
  * NL layers and NLEV levels: self.grid[level][layer]; T and W are grid[0] and grid[1];
  * per-layer step rows STEP[layer], a layer-cost matrix VIA_COSTS[from][to] and a mode per
    layer: "route", "links" (searched like "route" for now) or "none" (never a search state,
    but vias still claim it and check it);
  * a per-claimer radius table RADII ("thin", "wide", "via": one radius per level), the via
    spacing VIA_SPACE, the edge frame EDGE and the pad clearance PAD_CLEAR per level;
  * search() takes, besides the reference's arguments, level (default: 1 if wide else 0),
    via_level (default VIA_LEVEL = 1), layer_mask, ban, max_expand, no_via and via_cost
    (None: the VIA_COSTS table), and leaves last_status (the C core's RT_S_* numbers);
  * via_cost (>= 0) replaces the base via cost VIA_COST (configure's via_cost, the value
    VIA_COSTS is built from) and keeps each pair's extra: a change from a to b costs
    max(0, via_cost + VIA_COSTS[a][b] - VIA_COST);
  * a via from a state goes to every other usable layer (in the mask, not "none"), and
    needs via_ok on all NL layers at via_level;
  * pins (Router.lock / unlock): lock(net) pins a net, unlock(net) unpins it.  A pinned
    net's claims since the snapshot count as permanent: relax sees hard_grid(level), the
    snapshot grid folded with the claims (self.own) of the pinned nets, so it never crosses
    them and route_net never rips the net; rebuild() skips a pinned net's names (its log
    entry stays and is replayed); route_net refuses it; snapshot() makes it
    permanent and ends every pin.  hard_grid() / hard_novia() are what the C core keeps in
    hardT / hardW / hard_novia (base folded with the pinned owners).
  * [res] reservations (Router.reserve / release, made after the snapshot): reserve(net,
    cells, ...) holds, around each cell, the disc of the net's track radii on every level of
    its layer for net (folded into the grid and into hard_grid, like a pinned net's claims).
    A commit of net whose paths have reached every anchor makes it "used": it then folds
    nowhere, and a relaxed search of another net may not enter a cell of it that its net
    owns (self.own); a rebuild that drops the net makes it "active" again (anchors needed
    again); snapshot() ends the used ones and keeps the active ones (anchors reached are no
    longer needed; the snapshot grids hold no reservation).  Any change of state rebuilds
    the grid from the snapshot: snapshot grids, then the active reservations, then the log.
  * [cls] class mode (configure(classes=...), a gridrouter.class_table() result: the levels,
    radius rows, pad margins, no-via zones and edge frame it computed; tests/test_classes.py
    checks those numbers on their own).  One no-via plane per via size (novia is plane 0); a
    via claims its class's rad_via rows on every layer and a disc of rad_space[s] on every
    plane s; a pad claims its net's class's pad margins (+ G per power step) and, unless
    add_pad's allow_vias, its zone[s] on every plane s; search() takes via_plane (the plane
    via_ok reads); commit / add_via take cls (default: the net's class, set_net); route_net
    tries [(class, normal)] + [(fallback, normal) if allowed] + [(class, relaxed),
    (fallback if allowed else class, relaxed)], logs the class in the wide slot and appends
    each fallback laid to self.fallbacks; drop_to_plane tries the class, then the fallback
    if allowed.
With configure()'s [ml] arguments at their defaults (2 layers, 2 levels) every result
equals ref_router.py's: tests/test_ref_ml.py checks it.

Search semantics of the [ml] arguments (also those of rt_search_ml, gridrouter.c):
  * a state is only on a usable layer and never on a banned (layer, idx), sources included;
  * after the goal and max_cost tests, a search that has expanded max_expand > 0 states
    stops with MAX_EXPAND;
  * no_via: no layer change, and via_goal ends only at a target.
  * [links] links_mask, seed and vban (Router's links layers, README "Links layers and
    planes"): on a layer of links_mask a state is only on a cell of the layer's links mask,
    the cells of its area (configure(links=...)) within squared distance r2 of a seed cell
    (none without seeds); vban: cell indices where no layer change starts or lands and where
    a via_goal search does not end at a new via.
"""
import copy
import heapq

G = 0.1
NX = NY = NC = 0
BLOCK = 1 << 30
STRICT = False
DIRS = STEP = TURN = None
START = 0
WRONG_WAY = DIAGONAL = None
VIA_COST = 250
RIP_COST, MAX_RIPS = 150, 400
BEND_45, BEND_90 = 12, 40
RULES = {"edge": 0.3}
TRACK, TRACK_PWR = 0.20, 0.50
VIA_DIA = 0.60
# [ml]
NL, NLEV = 2, 2
VIA_COSTS = None            # [from layer][to layer]
MODE = None                 # per layer: "route", "links" or "none"
RADII = None                # claimer ("thin", "wide", "via") -> radius per level
VIA_SPACE = 8               # novia disc radius around a via centre
EDGE = None                 # edge frame width in mm per level
PAD_CLEAR = None            # pad clearance in mm per level (plus 0.1 mm per power step)
VIA_LEVEL = 1               # the level via_ok checks
CLASSES = None              # [cls] class mode: the class table (a gridrouter.class_table result)
NPLANES = 1                 # [cls] no-via planes (one per via size)
LINKS = {}                  # [links] layer -> (area: nc bytes, r2: squared radius in cells)
EXHAUSTED, FOUND, MAX_COST, MAX_EXPAND = 0, 1, 2, 3     # last_status (RT_S_*)


def _step(along_x):
    """Cost of each direction on a layer that runs along x (F.Cu) or along y (B.Cu)."""
    out = []
    for dx, dy, c in DIRS:
        f = DIAGONAL if dx and dy else 1.0 if (dx if along_x else dy) else WRONG_WAY
        out.append(int(round(c * f)))
    return out


def _turns():
    rows = []
    for ax, ay, _ in DIRS:
        row = []
        for bx, by, _ in DIRS:
            dot = (ax * bx + ay * by) / ((ax * ax + ay * ay) ** 0.5 * (bx * bx + by * by) ** 0.5)
            row.append(0 if dot > 0.9 else BEND_45 if dot > 0.5 else BEND_90 if dot > -0.1 else None)
        rows.append(row)
    rows.append([0] * len(DIRS))    # index START: start of a path or just after a via
    return rows


def configure(nx, ny, strict=False, cell=0.1, via_cost=250, rip_cost=150, max_rips=400,
              bend_45=12, bend_90=40, nl=2, nlev=2, step=None, layer_cost=None, mode=None,
              radii=None, via_space=8, edge=None, pad_clear=None, classes=None, links=None):
    """Set the module constants the way gen_pcb.py computes them.

    [ml] nl, nlev; step: nl rows (default: even layers along x, odd along y); layer_cost:
    nl x nl (default via_cost everywhere); mode: nl entries; radii: {"thin", "wide", "via"}
    -> nlev radii; edge, pad_clear: nlev values.  The defaults of the last three are the
    reference's and have 2 entries, so nlev > 2 needs them given.
    [cls] classes: a gridrouter.class_table() result; it sets nlev, radii, edge and
    pad_clear (radii and pad_clear from its default class, for the 2-level calls).
    [links] links: {layer: (area, r2)}, the links layers' areas and squared radii."""
    global G, NX, NY, NC, STRICT, DIRS, WRONG_WAY, DIAGONAL, START, STEP, TURN
    global VIA_COST, RIP_COST, MAX_RIPS, BEND_45, BEND_90
    global NL, NLEV, VIA_COSTS, MODE, RADII, VIA_SPACE, EDGE, PAD_CLEAR      # [ml]
    global CLASSES, NPLANES                                                 # [cls]
    global LINKS                                                            # [links]
    LINKS = dict(links or {})
    G, NX, NY, NC = cell, nx, ny, nx * ny
    STRICT = strict
    if STRICT:
        DIRS = [(1, 0, 10), (-1, 0, 10), (0, 1, 10), (0, -1, 10)]
        WRONG_WAY, DIAGONAL = 3.0, 1.0
    else:
        DIRS = [(1, 0, 10), (-1, 0, 10), (0, 1, 10), (0, -1, 10),
                (1, 1, 14), (1, -1, 14), (-1, 1, 14), (-1, -1, 14)]
        WRONG_WAY, DIAGONAL = 1.6, 1.2
    START = len(DIRS)
    VIA_COST, RIP_COST, MAX_RIPS = via_cost, rip_cost, max_rips
    BEND_45, BEND_90 = bend_45, bend_90
    TURN = _turns()
    CLASSES, NPLANES = classes, 1                                       # [cls]
    if classes is not None:
        d = classes.cls[classes.default]
        nlev = classes.nlev
        radii = {"thin": d["rad_track"], "wide": d["rad_track"], "via": d["rad_via"]}
        via_space = d["rad_space"][d["plane"]]
        edge = classes.edge if classes.edge is not None else [0.0] * nlev
        pad_clear = d["pad_margin"]
        NPLANES = classes.nplanes
    # [ml]
    NL, NLEV = nl, nlev
    STEP = [list(s) for s in step] if step is not None else [_step(l % 2 == 0) for l in range(nl)]
    VIA_COSTS = [list(c) for c in layer_cost] if layer_cost is not None else \
        [[via_cost] * nl for _ in range(nl)]
    MODE = list(mode) if mode is not None else ["route"] * nl
    RADII = {k: tuple(v) for k, v in radii.items()} if radii is not None else \
        {"thin": (3, 5), "wide": (5, 7), "via": (5, 7)}
    VIA_SPACE = via_space
    EDGE = tuple(edge) if edge is not None else (RULES["edge"] + 0.15, RULES["edge"] + 0.35)
    PAD_CLEAR = tuple(pad_clear) if pad_clear is not None else (0.30, 0.50)
    assert len(STEP) == NL and len(VIA_COSTS) == NL and len(MODE) == NL
    assert all(len(v) == NLEV for v in RADII.values()) and len(EDGE) == NLEV
    assert len(PAD_CLEAR) == NLEV


def links_masks(links_mask, seed):
    """[links] {layer: set of cell indices}: the links mask of each layer of links_mask."""
    out = {}
    if not links_mask:
        return out
    pts = sorted({(c % NX, c // NX) for c in seed})
    for layer in range(NL):
        if not links_mask >> layer & 1:
            continue
        area, r2 = LINKS[layer]
        R = 0
        while (R + 1) * (R + 1) <= r2:
            R += 1
        m = set()
        for a, b in pts:
            for j in range(max(0, b - R), min(NY - 1, b + R) + 1):
                for i in range(max(0, a - R), min(NX - 1, a + R) + 1):
                    c = j * NX + i
                    if area[c] and (i - a) ** 2 + (j - b) ** 2 <= r2:
                        m.add(c)
        out[layer] = m
    return out


_disc = {}


def disc(r):
    if r not in _disc:
        _disc[r] = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                    if dx * dx + dy * dy < (r + 0.5) ** 2]
    return _disc[r]


class Router:
    def __init__(self):
        self.grid = [[[0] * NC for _ in range(NL)] for _ in range(NLEV)]    # [ml] [level][layer]
        self.novia = bytearray(NC)          # via centre not allowed (pads, other vias)
        self.planes = [self.novia] + [bytearray(NC) for _ in range(NPLANES - 1)]  # [cls]
        self.netcls = {}                    # [cls] net -> (class, allow_fallback)
        self.vcls = {}                      # [cls] (net, (i, j)) -> class of that via
        self.fallbacks = []                 # [cls] (name, label, class, fallback class)
        self.edges = {}                     # net -> layer -> set of ((i,j),(i,j))
        self.stubs = {}                     # net -> [(layer, x0, y0, x1, y1)]
        self.vias = {}                      # net -> set of (i, j)
        self.padcell = {}                   # net -> {(layer, idx): (x, y) pad centre}
        self.width = {}
        self.failed = []
        self.own = None                     # (level, layer, idx) -> nets whose tracks claim it
        self.ewidth = {}
        self.pinned = set()                 # [ml] locked nets
        self.res = {}                       # [res] rid -> {net, cells, anchors, cov, state}
        self.res_next = 1
        self._replaying = False
        for lev, margin in zip(self.grid, EDGE):                            # [ml] every level
            m = int(margin / G + 0.999)
            for g in lev:
                for j in range(NY):
                    for i in range(NX):
                        if i < m or j < m or i > NX - 1 - m or j > NY - 1 - m:
                            g[j * NX + i] = BLOCK

    # [ml] the reference's two levels, as attributes
    T = property(lambda self: self.grid[0])
    W = property(lambda self: self.grid[1])

    # -- occupancy ---------------------------------------------------------
    @staticmethod
    def _claim(g, idx, net):
        v = g[idx]
        if v == 0:
            g[idx] = net
        elif v != net:
            g[idx] = BLOCK

    def claim_rect(self, net, layers, x0, y0, x1, y1, *ds):
        """[ml] ds: the margin per level (the reference's d_t, d_w); levels without one are
        not claimed."""
        for lev, d in zip(self.grid, ds):
            i0 = max(0, int((x0 - d) / G - 1e-6) + (1 if x0 - d > 0 else 0))
            j0 = max(0, int((y0 - d) / G - 1e-6) + (1 if y0 - d > 0 else 0))
            i1 = min(NX - 1, int((x1 + d) / G + 1e-6))
            j1 = min(NY - 1, int((y1 + d) / G + 1e-6))
            for layer in layers:
                g = lev[layer]
                for j in range(j0, j1 + 1):
                    base = j * NX
                    for i in range(i0, i1 + 1):
                        self._claim(g, base + i, net)

    def claim_disc(self, net, layer, i, j, *radii):
        """[ml] radii: one per level (the reference's r_t, r_w)."""
        own = self.own
        for li, (lev, r) in enumerate(zip(self.grid, radii)):
            g = lev[layer]
            for dx, dy in disc(r):
                a, b = i + dx, j + dy
                if 0 <= a < NX and 0 <= b < NY:
                    idx = b * NX + a
                    self._claim(g, idx, net)
                    if own is not None:
                        own.setdefault((li, layer, idx), set()).add(net)

    # -- rip-up support ------------------------------------------------------
    def snapshot(self):
        """Everything committed so far (pads, plane stubs, escapes) becomes permanent."""
        if self.res:                                                    # [res] not in the snapshot
            self._materialize(fold=False)
        self.snap = copy.deepcopy((self.grid, self.novia, self.edges, self.stubs,       # [ml]
                                   self.vias, self.ewidth, self.planes[1:], self.vcls))
        self.log = {}                       # net name -> [(net, path, wide, power)]
        self.own = {}
        self.rips = 0
        self.pinned = set()                 # [ml] a locked net is permanent now
        if self.res:                                                    # [res]
            for rid in sorted(self.res):
                x = self.res[rid]
                if x["state"] == "used":
                    del self.res[rid]
                else:
                    x["anchors"] -= x["cov"]
                    x["cov"] = set()
            self._fold_res()

    def rebuild(self, drop):
        """Remove the nets in drop and replay every other routed net."""
        for n in drop:
            if n in self.log and self.log[n][0][0] in self.pinned:              # [ml] kept
                continue
            items = self.log.pop(n, None)
            if items and self.res:                                      # [res] restored
                for x in self.res.values():
                    if x["net"] == items[0][0]:
                        x["cov"] = set()
                        x["state"] = "active"
        self._materialize()

    def _materialize(self, fold=True):
        """[res] The snapshot, then (fold) the active reservations, then the log replayed."""
        (self.grid, self.novia, self.edges, self.stubs,                                 # [ml]
         self.vias, self.ewidth, planes, self.vcls) = copy.deepcopy(self.snap)
        self.planes = [self.novia] + planes                                             # [cls]
        if fold:
            self._fold_res()
        self.own = {}
        self._replaying = True
        try:
            for items in self.log.values():
                for net, path, wide, power in items:
                    if CLASSES is not None:                             # [cls] wide: the class
                        self.commit(net, path, False, power, cls=wide)
                    else:
                        self.commit(net, path, wide, power)
        finally:
            self._replaying = False

    # -- [res] reservations ----------------------------------------------------------
    def reserve(self, net, cells, wide=False, power=0, cls=None, anchors=None):
        """Returns the rid.  Only after the snapshot."""
        assert self.own is not None, "reservations are modelled after the snapshot only"
        if CLASSES is None:
            rad = [r + int(power) for r in RADII["wide" if wide else "thin"]]
        else:
            rad = [r + int(power) for r in
                   CLASSES.cls[self.class_of(net) if cls is None else cls]["rad_track"]]
        held = set()
        for layer, idx in cells:
            i, j = idx % NX, idx // NX
            for li, r in enumerate(rad):
                for dx, dy in disc(r):
                    a, b = i + dx, j + dy
                    if 0 <= a < NX and 0 <= b < NY:
                        held.add((li, layer, b * NX + a))
        cells = list(dict.fromkeys(cells))
        rid = self.res_next
        self.res_next += 1
        self.res[rid] = dict(net=net, cells=held, state="active", cov=set(),
                             anchors=set([cells[0], cells[-1]] if anchors is None else anchors))
        for li, layer, idx in held:
            self._claim(self.grid[li][layer], idx, net)
        return rid

    def release(self, rid):
        del self.res[rid]
        self._materialize()

    def _fold_res(self):
        for rid in sorted(self.res):
            x = self.res[rid]
            if x["state"] == "active":
                for li, layer, idx in x["cells"]:
                    self._claim(self.grid[li][layer], idx, x["net"])

    def _res_commit(self, net, path):
        changed = False
        cells = set(path)
        for rid in sorted(self.res):
            x = self.res[rid]
            if x["net"] != net or x["state"] != "active" or not x["anchors"]:
                continue
            x["cov"] |= x["anchors"] & cells
            if x["cov"] == x["anchors"]:
                x["state"] = "used"
                changed = True
        if changed:
            self._materialize()

    def reservations(self):
        return {rid: (x["net"], x["state"]) for rid, x in sorted(self.res.items())}

    def relax_ban(self, level, net):
        """(layer, idx) of the cells of level a relaxed search of net may not enter: cells of a
        used reservation of another net that its net owns."""
        out = set()
        for x in self.res.values():
            if x["state"] != "used" or x["net"] == net:
                continue
            for li, layer, idx in x["cells"]:
                if li == level and x["net"] in self.own.get((li, layer, idx), ()):
                    out.add((layer, idx))
        return out

    def block_rect(self, x0, y0, x1, y1):
        self.claim_rect(BLOCK, tuple(range(NL)), x0, y0, x1, y1, *[0.0] * NLEV)        # [ml]
        for j in range(max(0, int(y0 / G)), min(NY - 1, int(y1 / G) + 1) + 1):
            for i in range(max(0, int(x0 / G)), min(NX - 1, int(x1 / G) + 1) + 1):
                for nv in self.planes:                                  # [cls] every plane
                    nv[j * NX + i] = 1

    def add_pad(self, net, layers, cx, cy, x0, y0, x1, y1, power, allow_vias=False):
        if CLASSES is None:
            self.claim_rect(net, layers, x0, y0, x1, y1,
                            *[c + 0.1 * power for c in PAD_CLEAR])                     # [ml]
            zones = [VIA_DIA / 2 + 0.1]
        else:                                                           # [cls]
            c = CLASSES.cls[self.class_of(net)]
            self.claim_rect(net, layers, x0, y0, x1, y1, *[m + G * power for m in c["pad_margin"]])
            zones = CLASSES.zone
        for nv, d in zip(self.planes, zones):
            if allow_vias:                                              # [cls]
                break
            for j in range(max(0, int((y0 - d) / G)), min(NY - 1, int((y1 + d) / G) + 1) + 1):
                for i in range(max(0, int((x0 - d) / G)), min(NX - 1, int((x1 + d) / G) + 1) + 1):
                    nv[j * NX + i] = 1
        cells = self.padcell.setdefault(net, {})
        for j in range(int(y0 / G) + 1, int(y1 / G) + 1):
            for i in range(int(x0 / G) + 1, int(x1 / G) + 1):
                if x0 < i * G < x1 and y0 < j * G < y1:
                    for layer in layers:
                        cells[(layer, j * NX + i)] = (cx, cy)

    # -- [ml] pins (lock / unlock) ---------------------------------------------
    def lock(self, net):
        self.pinned.add(net)

    def unlock(self, net):
        self.pinned.discard(net)

    def hard_grid(self, level):
        """The permanent grid of level, layer by layer: the snapshot grid with the claims of
        the pinned nets since the snapshot folded in (what relax may not cross)."""
        hard = self.snap[0][level]
        if (not self.pinned or not self.own) and not self.res:
            return hard
        hard = [list(g) for g in hard]
        for (li, layer, idx), nets in self.own.items():
            if li == level:
                for n in sorted(nets & self.pinned):
                    self._claim(hard[layer], idx, n)
        for rid in sorted(self.res):                                    # [res] the active ones
            x = self.res[rid]
            if x["state"] == "active":
                for li, layer, idx in x["cells"]:
                    if li == level:
                        self._claim(hard[layer], idx, x["net"])
        return hard

    def hard_novia(self, plane=0):
        """The permanent novia: the snapshot's, with the novia discs of the vias the pinned
        nets added since the snapshot.  [cls] plane: the no-via plane."""
        hv = bytearray(self.snap[1] if plane == 0 else self.snap[6][plane - 1])
        for net in self.pinned:
            for i, j in self.vias.get(net, set()) - self.snap[4].get(net, set()):
                rs = VIA_SPACE if CLASSES is None else \
                    CLASSES.cls[self.vcls[(net, (i, j))]]["rad_space"][plane]
                for dx, dy in disc(rs):
                    a, b = i + dx, j + dy
                    if 0 <= a < NX and 0 <= b < NY and not hv[b * NX + a]:
                        hv[b * NX + a] = 1
        return hv

    # -- [cls] classes -----------------------------------------------------------
    def set_net(self, net, cls=None, allow_fallback=None):
        k, fb = self.netcls.get(net, (CLASSES.default, False))
        self.netcls[net] = (k if cls is None else cls, fb if allow_fallback is None else allow_fallback)

    def class_of(self, net):
        return self.netcls.get(net, (CLASSES.default, False))[0]

    def via_ok(self, idx, net, level=None, plane=0):
        """[ml] every layer, on level (default VIA_LEVEL).  [cls] plane: the no-via plane."""
        if self.planes[plane][idx]:
            return False
        lev = self.grid[VIA_LEVEL if level is None else level]
        return all(g[idx] == 0 or g[idx] == net for g in lev)

    # -- search ------------------------------------------------------------
    def search(self, net, sources, targets, wide, goal=None, max_cost=None, via_goal=False,
               relax=False, level=None, via_level=None, max_expand=0, no_via=False,
               via_cost=None, layer_mask=None, ban=(), via_plane=0, links_mask=0, seed=(),
               vban=()):
        """A* from a set of (layer, idx) to a set of (layer, idx).

        via_goal=True instead stops at the first cell where a via fits
        (used to drop GND / +3V3 pads into their plane).
        [ml] arguments: see the module docstring.
        """
        self.last_cost, self.last_expanded = None, 0                    # [test instrumentation]
        self.last_status = EXHAUSTED                                    # [ml]
        if level is None:                                               # [ml]
            level = 1 if wide else 0
        lev = self.grid[level]
        hard = self.hard_grid(level) if relax else None                 # [ml] with the pins
        rban = self.relax_ban(level, net) if relax and self.res else ()  # [res]
        usable = [l for l in range(NL) if MODE[l] != "none"             # [ml]
                  and (layer_mask is None or layer_mask >> l & 1)]
        ban = set(ban)                                                  # [ml]
        lmask = links_masks(links_mask, seed)                           # [links]
        vban = set(vban)

        def masked(layer, idx):                                         # [links]
            m = lmask.get(layer)
            return m is not None and idx not in m
        dist, prev, heap = {}, {}, []
        if goal:
            gi, gj = goal

            def h(layer, idx):
                dx, dy = abs(idx % NX - gi), abs(idx // NX - gj)
                return max(0, (10 * (dx + dy) if STRICT else 10 * max(dx, dy) + 4 * min(dx, dy)) - 30)
        else:
            def h(layer, idx):
                return 0
        for layer, idx in sources:
            if layer not in usable or (layer, idx) in ban or masked(layer, idx):   # [ml] [links]
                continue
            v = lev[layer][idx]
            if v == 0 or v == net or (hard and hard[layer][idx] in (0, net)
                                      and (layer, idx) not in rban):    # [res]
                dist[(layer, idx, START)] = 0
                heapq.heappush(heap, (h(layer, idx), 0, layer, idx, START))
        while heap:
            f, d, layer, idx, dr = heapq.heappop(heap)
            k = (layer, idx, dr)
            if dist.get(k, 1 << 60) < d:
                continue
            self.last_expanded += 1                                     # [test instrumentation]
            s = (layer, idx)
            if via_goal:
                if s in targets or (not no_via and idx not in vban              # [links]
                                    and self.via_ok(idx, net, via_level, via_plane)):
                    self.last_cost = d                                  # [test instrumentation]
                    self.last_status = FOUND                            # [ml]
                    return self._trace(prev, k), s not in targets
            elif s in targets:
                self.last_cost = d                                      # [test instrumentation]
                self.last_status = FOUND                                # [ml]
                return self._trace(prev, k), False
            if max_cost is not None and d > max_cost:
                self.last_status = MAX_COST                             # [ml]
                return None, False
            if max_expand and self.last_expanded >= max_expand:         # [ml]
                self.last_status = MAX_EXPAND
                return None, False
            i, j = idx % NX, idx // NX
            g = lev[layer]
            turn = TURN[dr]
            step = STEP[layer]
            for nd_i, (dx, dy, _) in enumerate(DIRS):
                c = step[nd_i]
                t = turn[nd_i]
                if t is None:
                    continue
                a, b = i + dx, j + dy
                if not (0 <= a < NX and 0 <= b < NY):
                    continue
                n = b * NX + a
                if (layer, n) in ban or masked(layer, n):               # [ml] [links]
                    continue
                v = g[n]
                if v != 0 and v != net:
                    if hard is None or hard[layer][n] not in (0, net) or (layer, n) in rban:
                        continue
                    t += RIP_COST
                nd = d + c + t
                key = (layer, n, nd_i)
                if nd < dist.get(key, 1 << 60):
                    dist[key] = nd
                    prev[key] = k
                    heapq.heappush(heap, (nd + h(layer, n), nd, layer, n, nd_i))
            if not via_goal and not no_via and idx not in vban and \
                    self.via_ok(idx, net, via_level, via_plane):        # [links] vban
                for other in usable:                                    # [ml] every other layer
                    if other == layer or (other, idx) in ban or masked(other, idx):  # [links]
                        continue
                    v = lev[other][idx]
                    if v == 0 or v == net or (hard and hard[other][idx] in (0, net)
                                              and (other, idx) not in rban):    # [res]
                        vc = VIA_COSTS[layer][other]                            # [ml]
                        if via_cost is not None:        # the search's base, the pair's extra
                            vc = max(0, via_cost + vc - VIA_COST)
                        nd = d + vc + (0 if v == 0 or v == net else RIP_COST)
                        key = (other, idx, START)
                        if nd < dist.get(key, 1 << 60):
                            dist[key] = nd
                            prev[key] = k
                            heapq.heappush(heap, (nd + h(other, idx), nd, other, idx, START))
        return None, False

    @staticmethod
    def _trace(prev, s):
        path = [s[:2]]
        while s in prev:
            s = prev[s]
            path.append(s[:2])
        return path[::-1]

    # -- committing --------------------------------------------------------
    def commit(self, net, path, wide, power, end_via=False, cls=None):
        if CLASSES is None:
            self.width[net] = TRACK_PWR if wide else self.width.get(net, TRACK)
            rad = [r + int(power) for r in RADII["wide" if wide else "thin"]]  # [ml] per level
            w = TRACK_PWR if wide else TRACK
        else:                                                           # [cls]
            cls = self.class_of(net) if cls is None else cls
            w = CLASSES.cls[cls]["track"]
            self.width[net] = max(self.width.get(net, 0.0), w)
            rad = [r + int(power) for r in CLASSES.cls[cls]["rad_track"]]
        edges = self.edges.setdefault(net, {l: set() for l in range(NL)})  # [ml]
        cells = self.padcell.get(net, {})
        for k, (layer, idx) in enumerate(path):
            i, j = idx % NX, idx // NX
            self.claim_disc(net, layer, i, j, *rad)                     # [ml]
            if k:
                pl, pidx = path[k - 1]
                if pl == layer:
                    a = (pidx % NX, pidx // NX)
                    e = (min(a, (i, j)), max(a, (i, j)))
                    edges[layer].add(e)
                    self.ewidth[(net, layer, e)] = w                    # [cls]
                else:
                    self.add_via(net, i, j, power, cls)
        for layer, idx in (path[0], path[-1]):
            c = cells.get((layer, idx))
            if c:
                x, y = (idx % NX) * G, (idx // NX) * G
                st = self.stubs.setdefault(net, [])
                if abs(x - c[0]) > 1e-6:
                    st.append((layer, c[0], c[1], x, c[1]))
                if abs(y - c[1]) > 1e-6:
                    st.append((layer, x, c[1], x, y))
        if end_via:
            idx = path[-1][1]
            self.add_via(net, idx % NX, idx // NX, power, cls)
        if self.res and not self._replaying:                            # [res]
            self._res_commit(net, path)

    def add_via(self, net, i, j, power, cls=None):
        if (i, j) in self.vias.setdefault(net, set()):
            return
        self.vias[net].add((i, j))
        if CLASSES is None:
            rad = [r + int(power) for r in RADII["via"]]                # [ml] per level
            spaces = [VIA_SPACE]
        else:                                                           # [cls]
            cls = self.class_of(net) if cls is None else cls
            self.vcls[(net, (i, j))] = cls
            rad = [r + int(power) for r in CLASSES.cls[cls]["rad_via"]]
            spaces = CLASSES.cls[cls]["rad_space"]
        for layer in range(NL):                                         # [ml] every layer
            self.claim_disc(net, layer, i, j, *rad)
        for nv, rs in zip(self.planes, spaces):     # [cls] each plane at its spacing
            for dx, dy in disc(rs):         # 0.8 mm centre spacing between any two vias
                a, b = i + dx, j + dy
                if 0 <= a < NX and 0 <= b < NY:
                    nv[b * NX + a] = 1

    # -- nets --------------------------------------------------------------
    def route_net(self, net, name, pads, wide, power):
        """pads: [(cx, cy, layers, cells, label, bbox)].  Prim-style: grow one tree.

        If a pad cannot be reached, the path is searched again through other
        nets' tracks; the nets in the way are ripped up and returned so that
        the caller can route them again.
        """
        if net in self.pinned:                                          # [ml]
            raise ValueError("route_net: net %d is locked" % net)
        self.failed = [f for f in self.failed if f[0] != name]
        if CLASSES is None:
            attempts = ((wide, False), (False, False), (wide, True), (False, True))
        else:                                                           # [cls]
            k, allow = self.netcls.get(net, (CLASSES.default, False))
            fb = CLASSES.cls[k]["fallback"] if allow else None
            attempts = [(k, False)] + ([(fb, False)] if fb else []) + [(k, True), (fb or k, True)]
        todo = list(pads[1:])
        tree = set(pads[0][3])
        done = [(pads[0][0], pads[0][1])]
        ripped = []
        while todo:
            todo.sort(key=lambda p: min(abs(p[0] - x) + abs(p[1] - y) for x, y in done))
            p = todo.pop(0)
            targets = set(p[3])
            goal = (int(round(p[0] / G)), int(round(p[1] / G)))
            path = None
            for w, relax in attempts:                                   # [cls]
                if relax and self.rips >= MAX_RIPS:
                    break
                if CLASSES is None:
                    path, _ = self.search(net, tree, targets, w, goal=goal, relax=relax)
                else:                                                   # [cls]
                    c = CLASSES.cls[w]
                    path, _ = self.search(net, tree, targets, False, goal=goal, relax=relax,
                                          level=c["level"], via_level=c["via_level"],
                                          via_plane=c["plane"])
                if path is None:
                    continue
                if relax:
                    li = (1 if w else 0) if CLASSES is None else CLASSES.cls[w]["level"]
                    nets = set()
                    for layer, idx in path:
                        nets |= self.own.get((li, layer, idx), set())
                    nets.discard(net)
                    victims = [nm for nm, items in self.log.items() if items[0][0] in nets]
                    self.rips += 1
                    self.rebuild(victims)
                    ripped += victims
                    lev = self.grid[li]                                 # [ml]
                    if any(lev[layer][idx] not in (0, net) for layer, idx in path):
                        path = None
                        continue
                break
            if path is None:
                self.failed.append((name, p[4]))
                continue
            self.log.setdefault(name, []).append((net, path, w, power))
            if CLASSES is None:
                self.commit(net, path, w, power)
            else:                                                       # [cls]
                if w != attempts[0][0]:
                    self.fallbacks.append((name, p[4], attempts[0][0], w))
                self.commit(net, path, False, power, cls=w)
            tree.update(path)
            tree.update(targets)
            done.append((p[0], p[1]))
        return ripped

    def drop_to_plane(self, net, name, pad, joined):
        """Short stub from an SMD pad to a via into the plane (or to an existing stub)."""
        if CLASSES is not None:                                         # [cls]
            k, allow = self.netcls.get(net, (CLASSES.default, False))
            fb = CLASSES.cls[k]["fallback"] if allow else None
            for kk in [k] + ([fb] if fb else []):
                c = CLASSES.cls[kk]
                path, new_via = self.search(net, set(pad[3]), joined, False, max_cost=600,
                                            via_goal=True, level=c["level"],
                                            via_level=c["via_level"], via_plane=c["plane"])
                if path is not None:
                    self.commit(net, path, False, False, end_via=new_via, cls=kk)
                    if kk != k:
                        self.fallbacks.append((name, pad[4], k, kk))
                    joined.update(path)
                    return True
            self.failed.append((name, pad[4]))
            return False
        for wide in (True, False):
            path, new_via = self.search(net, set(pad[3]), joined, wide,
                                        max_cost=600, via_goal=True)
            if path is not None:
                self.commit(net, path, wide, False, end_via=new_via)
                if not wide:
                    self.width[net] = min(self.width.get(net, TRACK), TRACK)
                joined.update(path)
                return True
        self.failed.append((name, pad[4]))
        return False

    # -- output (emit() with pcbnew calls replaced by plain tuples) ---------
    def routes(self):
        segs = []
        for net, layers in self.edges.items():
            for layer, edges in layers.items():
                edges = set(edges)                                      # [copy: do not prune self.edges]
                anchor = {(idx % NX, idx // NX) for (l, idx) in self.padcell.get(net, {}) if l == layer}
                anchor |= self.vias.get(net, set())
                while True:                 # drop spurs: unused ends of pin escapes
                    deg = {}
                    for a, b in edges:
                        deg[a] = deg.get(a, 0) + 1
                        deg[b] = deg.get(b, 0) + 1
                    spur = {e for e in edges
                            if any(deg[c] == 1 and c not in anchor for c in e)}
                    if not spur:
                        break
                    edges -= spur
                adj = {}
                for a, b in edges:
                    adj.setdefault(a, []).append(b)
                    adj.setdefault(b, []).append(a)
                seen = set()
                for a, b in sorted(edges):
                    if (a, b) in seen:
                        continue
                    d = (b[0] - a[0], b[1] - a[1])
                    w = self.ewidth[(net, layer, (a, b))]
                    start, end = a, b
                    seen.add((a, b))
                    while True:             # extend forward
                        nxt = (end[0] + d[0], end[1] + d[1])
                        e = (min(end, nxt), max(end, nxt))
                        if len(adj[end]) == 2 and e in edges and e not in seen \
                                and self.ewidth[(net, layer, e)] == w:
                            seen.add(e)
                            end = nxt
                        else:
                            break
                    while True:             # extend backward
                        nxt = (start[0] - d[0], start[1] - d[1])
                        e = (min(start, nxt), max(start, nxt))
                        if len(adj[start]) == 2 and e in edges and e not in seen \
                                and self.ewidth[(net, layer, e)] == w:
                            seen.add(e)
                            start = nxt
                        else:
                            break
                    segs.append((layer, start[0] * G, start[1] * G, end[0] * G, end[1] * G, w, net))
        for net, stubs in self.stubs.items():
            for layer, x0, y0, x1, y1 in stubs:
                segs.append((layer, x0, y0, x1, y1, TRACK, net))
        vias = [(i * G, j * G, net) for net, vs in self.vias.items() for i, j in vs]
        return segs, vias
