# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Board driver for the real-board tests (KA-1..KA-6): copy a board and its project files to
a temporary folder, route it with gridrouter, write the result into the copy, fill the
zones, run KiCad's DRC and the plane checks, and report the figures.

Runs in KiCad's Python (it imports pcbnew).  It is modelled on hw-skills' pcblib.Driver
(class Driver, Rules, route_board), ported, not imported, and it uses only the router's
public API.  Where pcblib or the dongle's gen_pcb.py write the router's grids directly,
this driver does without, and each such place is listed in GAPS (and in every report), to
be replaced as the API grows (plan milestones in brackets).

Steps of run():
  a. copy the copy set (board + project files, renamed to one project name) to a new folder;
  b. load the board; read pads (through-hole pads on every router layer), the outline, rule
     areas,
     copper zones (a net with a zone is a plane net), the .kicad_pro net classes and
     assignments and the .kicad_dru rules, folded into a per-net class table
     (kifiles.class_table);
  c. build a Router (2 layers, F.Cu and B.Cu, unless the "layers" option asks for more) with
     radii and margins from those rules (as pcblib's
     Rules.router()), add pads and keep-outs, lay the board's own copper (when not
     stripped) as fixed copper (add_fixed_segment / add_fixed_via, the items' UUIDs kept on
     the board), group pads and copper by KiCad's connectivity into route_net entries built
     with r.cluster, drop each plane-net pad that is not on its zone to a via, snapshot(),
     then route the signal nets in pcblib's order (named nets
     first, then nets with a via or length rule, then the rest, longest first), ripped nets
     going back on the queue, with r.queue_remaining = the number of nets left in the queue;
     then up to three settle rounds (failed nets ripped and routed again);
  d. gridrouter.kicad.emit into the copy, fill the zones, save;
  e. kicad-cli pcb drc --format json --severity-all --refill-zones --save-board (no
     schematic parity: the copy sets hold no schematic);
  f. the original planes.py of BR-02-69 on the routed copy, and its --plant self-check on a
     second copy (in KiCad's Python, as subprocesses);
  g. report.json and report.txt in the run folder.

Options (opts, or the command line): max_rips, cell, order, settle, classes, and layers: None (the
2-layer router), a number of layers N (F.Cu, In1.Cu .. In(N-2).Cu, B.Cu; the inner layers get
the mode of the "inner" option, "none" by default, so that they are claimed but not routed
on), or a list of router layer dicts (gridrouter.Router layers=; names are KiCad copper layer
names).  The pass criteria of the KA tests do not depend on it.

layers="planes" (KA-1): the board's copper layers; each inner layer that carries a copper
zone is a "links" layer (link_max 3 mm, min_neck 1 mm, the zone's clearance) with the plane
of its main zone's net (the lowest priority, then the largest): outline the cells inside that
net's zones on the layer (less the zone clearance from the board edge), keepout the cells
within their clearance of the other nets' zones there (the /+3V3_U1 island), of rule areas
that forbid zone fills and of bare holes.  An inner layer with no zone gets the "inner" mode.
drop_all=1: every cluster of an inner plane's net is dropped to a via unless it already has a
pad or via on that plane (the F.Cu / B.Cu fills are not counted), each on a via of its own
(no joining) with at most PLANE_DROP_MAX mm of track.

escape="U2[,U3]" (KA-1, KA-2): the escape planner (gridrouter.escape) on those footprints,
after the pads and before the board's copper, in the documented order plan -> apply ->
fixed copper -> plane drops -> snapshot -> route.  The Part is read from the footprint
(_part): signal pads, the exposed pad (pads whose number repeats, or on the footprint's
centre; its holes are obstacles), the F.Fab outline as body, the series part of each pin (the
nearest pad of its net on a 2-pad part, within SERIES_DIST), the no-via and zone nets, the
pins already joined by copper ("existing"), other parts' pads and the board's copper near it.
escape_mode "reserve": apply(mode="reserve"), and the fixed pieces it laid written into the
board as tracks and vias (so that KiCad's connectivity, the clusters and DRC see them; they
are not laid again as the board's copper); "commit": the escapes are copper, emitted with the
routes.  route=0: no plane drops and no routing (KA-2 checks the escapes alone).
via_pad_dist (class mode): the router rule of that name (the rule file's via-to-pad
distance, which the folded class table does not carry).  run(check=f) calls f(driver, plan)
after each plan, before it is applied; what it returns goes in the report.

classes=True (KA-3, KA-4): class mode (README "Net classes").  The folded class table becomes
the router's class table (one class per folded class: its track width, its clearance raised to
the board minimum, its via size; no fallback), with the rules hole_clearance
(min_hole_clearance, default 0.25), hole_to_hole (min_hole_to_hole) and edge_clearance
(min_copper_edge_clearance); every net is set to its class before its pads are added; the
pads get no extra clearance cells and route_net's wide flag is not used; emit lays each via at
its class's size.  After the snapshot, the via sites around U2 are counted for the smallest via
with its own no-via plane and with the plane of the largest via (report "via_sites").

Command line (KiCad's Python):
    python3 tests/boards/driver.py COPY_SET OUT_DIR [--max-rips N] [--cell MM] [--order NET,NET]
                                   [--layers N|planes] [--inner route|links|none] [--classes 1]
                                   [--escape REF[,REF]] [--escape-mode reserve|commit] [--route 0]
                                   [--via-pad-dist MM] [--drop-all 1]
COPY_SET is a key of COPY_SETS; GRIDROUTER_KA_DIR names the evidence folder.
"""
import collections
import json
import math
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.dirname(HERE)
REPO = os.path.dirname(TESTS)
for p in (TESTS, REPO):
    if p not in sys.path:
        sys.path.insert(0, p)

import pcbnew  # noqa: E402

import gridrouter  # noqa: E402
import gridrouter.kicad  # noqa: E402
from gridrouter import escape  # noqa: E402
from boards import kifiles  # noqa: E402

TO = pcbnew.ToMM


def MM(v):
    return int(round(float(v) * 1e6))


# Copy sets: board, the folder its project files come from (renamed to that folder's project
# name), and whether the board's own copper is removed first ("strip": the router then routes
# the whole board) or kept as fixed copper.  Paths are relative to GRIDROUTER_KA_DIR.
COPY_SETS = {
    "BR-02-68-user": {"board": "hwtmp/BR-02-68/user.kicad_pcb", "project": "hwtmp/BR-02-68/setup",
                      "strip": False},
    "BR-02-62-run": {"board": "hwtmp/BR-02-62/run/obd2_dongle.kicad_pcb", "project": "hwtmp/BR-02-62/run",
                     "strip": True},
    "BR-02-64-run": {"board": "hwtmp/BR-02-64/run/obd2_dongle.kicad_pcb", "project": "hwtmp/BR-02-64/run",
                     "strip": True},
    "BR-02-70-user": {"board": "hwtmp/BR-02-70/user.kicad_pcb", "project": "hwtmp/BR-02-70/run",
                      "strip": False},
}
PLANES_PY = os.path.join("hwtmp", "BR-02-69", "planes.py")
SKIP_FILES = (".kicad_pcb", ".lck", "DRC.json", "fp-info-cache", ".DS_Store")

# Router settings of pcblib.py (G, WRONG_WAY, DIAGONAL, VIA_COST, MAX_RIPS, ...).
DEFAULTS = {"cell": 0.1, "wrong_way": 2.0, "diagonal": 1.5, "via_cost": 400, "rip_cost": 150,
            "max_rips": 600, "order": (), "settle": 3, "layers": None, "inner": "none",
            "escape": "", "escape_mode": "reserve", "escape_reach": 1.2, "route": 1,
            "via_pad_dist": None, "drop_all": 0}
# layers="planes": the inner layers that carry a zone (README "Links layers and planes")
PLANE_LINK_MAX, PLANE_MIN_NECK = 3.0, 1.0
# drop_all: the longest track of one plane drop, mm.  planes.py fails a GND or +3V3 chain on
# F.Cu / B.Cu longer than 6 mm; a drop ends on a via of its own (no joining onto other
# tracks), so its chain is its own stub, and this leaves 1 mm for the stub emit adds to the
# pad's centre (max_cost already takes off the last step the search may take past it: one
# step and a bend, under 7 cells of cost 10).
PLANE_DROP_MAX = 5.0
_PROBES = []            # pcbnew probe tracks of _antipads, kept referenced
SERIES_DIST = 3.0       # mm: a 2-pad part's pad of a pin's net this close is its series part

# Direct grid writes of pcblib.Driver / gen_pcb.py that this driver leaves out, for lack of an
# API (plan milestone that brings one in brackets).
GAPS = [
    "no-via cells (r.novia): rule areas that forbid vias are kept free of vias by blocking the W "
    "level of both layers with block_cells (which also bars wide tracks there); pcblib writes "
    "novia [block_vias, architecture item 4]",
    "no-via cells under inner-layer copper (r.novia): left out; inner-layer tracks are laid "
    "only when the router has that layer (layers option), else left out [block_vias]",
    "board frame of a non-rectangular outline: novia = 1 on frame cells left out (the claim_disc "
    "W radius keeps vias off) [block_vias]",
    "fixed copper of a net with extra clearance (legacy mode): laid with add_fixed_segment / "
    "add_fixed_via at the board clearance, which have no extra-clearance argument (class mode: "
    "the net's class clearance); pcblib claimed it at the net's clearance",
    "plane mask (novia = 1 where a via would miss every zone of a partial plane net) around "
    "drop_to_plane: left out, so a drop of /+3V3_U1 may end on a via outside its zones "
    "[block_vias or a per-search layer mask]",
    "no-via nets (novia memset to 2 around route_net): left out, the rule file's no-via nets "
    "are routed with vias allowed [no_via, M5]",
    "widen() for nets with extra clearance (BLOCK written into T/W near other nets' copper): "
    "left out [classes, M7]",
    "feud protection (victim cells written into hardT/hardW): left out [lock, M6]",
]


def _rc(d, g):
    """Router disc radius in cells for a centre-to-centre distance d mm (pcblib._rc)."""
    return max(0, int(math.ceil(round(d / g - 0.5, 6))))


def ka_dir():
    d = os.environ.get("GRIDROUTER_KA_DIR")
    return d if d and os.path.isdir(d) else None


def kicad_cli():
    """kicad-cli: KICAD_CLI, else beside this KiCad's Python (macOS app bundle), else PATH."""
    if os.environ.get("KICAD_CLI"):
        return os.environ["KICAD_CLI"]
    p = os.path.realpath(sys.executable)
    while p and os.path.basename(p) != "Contents" and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    cand = os.path.join(p, "MacOS", "kicad-cli")
    if os.path.basename(p) == "Contents" and os.path.isfile(cand):
        return cand
    return shutil.which("kicad-cli") or "kicad-cli"


def copy_set(name, dest, root=None):
    """Copy a copy set into dest (created): the project folder's files except boards, DRC
    reports and lock files, then the board as <project>.kicad_pcb.  Returns the board path."""
    root = root or ka_dir()
    cs = COPY_SETS[name]
    proj = os.path.join(root, cs["project"])
    pros = sorted(f for f in os.listdir(proj) if f.endswith(".kicad_pro"))
    if len(pros) != 1:
        raise RuntimeError("%s: expected one .kicad_pro, found %s" % (proj, pros))
    stem = pros[0][:-len(".kicad_pro")]
    os.makedirs(dest)
    for f in sorted(os.listdir(proj)):
        src = os.path.join(proj, f)
        if f.endswith(SKIP_FILES) or f.startswith(("_autosave", "~")) or f.endswith("-backups"):
            continue
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(dest, f))
        else:
            shutil.copy(src, os.path.join(dest, f))
    board = os.path.join(dest, stem + ".kicad_pcb")
    shutil.copy(os.path.join(root, cs["board"]), board)
    return board


class Driver:
    """Routes a loaded board (see the module text).  r is the gridrouter.Router."""

    def __init__(self, board, pro_path, dru_path, opts, log=print, check=None):
        self.board, self.log, self.check = board, log, check
        self.o = dict(DEFAULTS, **(opts or {}))
        self.G = G = float(self.o["cell"])
        self.notes = []
        poly = pcbnew.SHAPE_POLY_SET()
        if not board.GetBoardPolygonOutlines(poly, False) or poly.OutlineCount() == 0:
            raise RuntimeError("the board has no closed outline on Edge.Cuts")
        bb = poly.BBox()
        self.ox, self.oy = TO(bb.GetLeft()), TO(bb.GetTop())
        self.bw, self.bh = TO(bb.GetWidth()), TO(bb.GetHeight())
        self.nx, self.ny = int(round(self.bw / G)) + 1, int(round(self.bh / G)) + 1
        names = set()
        for fp in board.GetFootprints():
            names.update(p.GetNetname() for p in fp.Pads())
        names.update(t.GetNetname() for t in board.GetTracks())
        names.discard("")
        self.codes = {n: k + 1 for k, n in enumerate(sorted(names))}
        self.names = {v: k for k, v in self.codes.items()}
        self.free = len(self.codes) + 1
        self.netinfo = {n: board.FindNet(n) for n in self.codes}
        self._rules(pro_path, dru_path)
        self.inner_planes = {}              # net name: [KiCad layer ids of its inner planes]
        if self.o["layers"] == "planes":
            layers = self._plane_layers(poly)
        else:
            layers = router_layers(self.o["layers"], self.o["inner"])
        extra = {} if layers is None else {"layers": layers}
        r = self.r = gridrouter.Router(
            self.nx, self.ny, G, strict=False, wrong_way=self.o["wrong_way"], diagonal=self.o["diagonal"],
            via_cost=self.o["via_cost"], rip_cost=self.o["rip_cost"], max_rips=self.o["max_rips"],
            bend_45=12, bend_90=40, **self.router_args, **extra)
        r.skip_joined_stubs = True
        if self.classes:                    # every net's class before its pads (class mode)
            for name, code in sorted(self.codes.items(), key=lambda x: x[1]):
                r.set_net(code, cls=self.cls[name])
        # KiCad layer id of each router layer (by name: KiCad 10 renumbered the copper layers)
        self.kid = [pcbnew.F_Cu, pcbnew.B_Cu] if layers is None else \
            gridrouter.kicad.layer_ids(board, r, pcbnew)
        self.nl = len(self.kid)
        self._outside(poly)
        self.planes = self._zones()
        self._pads()
        self.escapes, self.planned, self.plans = {}, {}, {}   # ref: report; uuid: piece id
        self._planned_items = []
        for ref in [x for x in str(self.o["escape"] or "").split(",") if x]:
            self._escape(ref)
        self._existing()
        self.clusters = self._clusters()

    # -- rules ------------------------------------------------------------------------
    def _rules(self, pro_path, dru_path):
        """Widths and clearances (pcblib.Rules), from the project and the folded class table."""
        G = self.G
        self.project = kifiles.read_project(pro_path)
        self.dru = kifiles.read_dru(dru_path) if dru_path and os.path.exists(dru_path) else []
        nets = sorted(self.codes)
        self.table, self.cls, notes = kifiles.class_table(self.project, self.dru, nets)
        self.notes += notes
        classes_of = lambda n: kifiles.net_class(self.project, n)
        self.no_via = kifiles.no_via_nets(self.dru, nets, classes_of)
        self.max_length = kifiles.max_lengths(self.dru, nets, classes_of)
        pr = self.project["rules"]
        d = self.project["classes"].get("Default", {"track": 0.2, "clearance": 0.2, "via_dia": 0.6,
                                                     "via_drill": 0.3})
        dru_floor = [lim["min"] for rule in self.dru if rule["condition"] is None
                     for c, lim in rule["constraints"] if c == "clearance" and "min" in lim]
        self.track = d["track"]
        self.clear = max([d["clearance"], float(pr.get("min_clearance", 0.0))] + dru_floor)
        rows = [self.table[self.cls[n]] for n in nets]
        self.via_dia = max([d["via_dia"]] + [row["via_dia"] for row in rows])
        self.via_drill = max([d["via_drill"]] + [row["via_drill"] for row in rows])
        self.edge = float(pr.get("min_copper_edge_clearance", 0.0))
        self.hole_to_hole = float(pr.get("min_hole_to_hole", 0.0))
        self.net = {n: (self.table[self.cls[n]]["track"], max(self.table[self.cls[n]]["clearance"], self.clear))
                    for n in nets}
        widest = max([w for w, _ in self.net.values()] + [self.track])
        self.track_wide = max(widest, min(0.5, self.via_dia))
        c, big = self.clear, max(self.track_wide, self.via_dia)
        self.router_args = dict(
            track=self.track, track_wide=self.track_wide,
            r_track=self.radii(self.track), r_wide=self.radii(self.track_wide), r_via=self.radii(self.via_dia),
            r_via_space=_rc(max(self.via_dia + c, self.via_drill + self.hole_to_hole), G),
            pad_clear=(c + self.track / 2 + G / 2, c + big / 2 + G / 2), pad_novia=self.via_dia / 2 + 0.1,
            edge_margin=(self.edge + self.track / 2 + 0.05, self.edge + big / 2 + 0.05))
        self.classes = None
        if self.o.get("classes"):           # class mode: the folded table is the class table
            self.classes = {k: {"track": row["track"], "clearance": max(row["clearance"], self.clear),
                                "via_dia": row["via_dia"], "drill": row["via_drill"]}
                            for k, row in sorted(self.table.items())}
            self.class_rules = {"hole_clearance": float(pr.get("min_hole_clearance", 0.25)),
                                "hole_to_hole": self.hole_to_hole, "edge_clearance": self.edge}
            if self.o.get("via_pad_dist") is not None:
                self.class_rules["via_pad_dist"] = float(self.o["via_pad_dist"])
            self.router_args = dict(classes=self.classes, rules=self.class_rules)

    def _plane_layers(self, poly):
        """The Router layers= list of layers="planes" (see the module text)."""
        b, G, nx, ny = self.board, self.G, self.nx, self.ny
        n = b.GetCopperLayerCount()
        names = gridrouter.default_layer_names(n)
        rect = abs(poly.Area() / 1e12 - self.bw * self.bh) < 0.01 * self.bw * self.bh
        if not rect:
            self.notes.append("layers=planes: the outline is not its box; the plane outlines "
                              "are not pulled back from its edge")
        out = []
        self.plane_info = []
        for k, nm in enumerate(names):
            if k in (0, n - 1):
                out.append({"name": nm})
                continue
            lid = b.GetLayerID(nm)
            zones = [z for z in b.Zones() if lid in list(z.GetLayerSet().CuStack())]
            fills = [z for z in zones if not z.GetIsRuleArea() and z.GetNetname() in self.codes]
            if not fills:
                out.append({"name": nm, "mode": self.o["inner"]})
                continue

            def area(z):
                bb = z.GetBoundingBox()
                return TO(bb.GetWidth()) * TO(bb.GetHeight())
            main = min(fills, key=lambda z: (z.GetAssignedPriority(), -area(z), z.GetZoneName()))
            net = main.GetNetname()
            clr = lambda z: TO(z.GetLocalClearance() or 0)
            own = [z for z in fills if z.GetNetname() == net]
            clear = max([clr(z) for z in own] + [self.clear])
            outline, keep = bytearray(nx * ny), bytearray(nx * ny)

            def cells(bb, grow):
                i0, j0 = self.cell(TO(bb.GetLeft()) - grow, TO(bb.GetTop()) - grow)
                i1, j1 = self.cell(TO(bb.GetRight()) + grow, TO(bb.GetBottom()) + grow)
                for j in range(max(0, j0 - 1), min(ny - 1, j1 + 1) + 1):
                    for i in range(max(0, i0 - 1), min(nx - 1, i1 + 1) + 1):
                        yield i, j, pcbnew.VECTOR2I(MM(self.ox + i * G), MM(self.oy + j * G))
            e = max(clear, self.edge)
            for z in own:
                ol = z.Outline()
                for i, j, p in cells(z.GetBoundingBox(), 0):
                    x, y = i * G, j * G
                    if rect and min(x, self.bw - x, y, self.bh - y) < e - 1e-9:
                        continue
                    if ol.Contains(p):
                        outline[j * nx + i] = 1
            others = []
            for z in zones:
                if z.GetIsRuleArea():
                    if not z.GetDoNotAllowZoneFills():
                        continue
                    grow = 0.0
                elif z.GetNetname() != net:
                    grow = max(clr(z), clear)
                else:
                    continue
                others.append(z.GetZoneName() or z.GetNetname())
                ol = z.Outline()
                for i, j, p in cells(z.GetBoundingBox(), grow):
                    if ol.Collide(p, MM(grow)):
                        keep[j * nx + i] = 1
            for fp in b.GetFootprints():        # bare holes: no plane over them (their box)
                for pad in fp.Pads():
                    if pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH and pad.GetDrillSize().x > 0:
                        bb = pad.GetBoundingBox()
                        x0, y0 = TO(bb.GetLeft()) - self.ox - clear, TO(bb.GetTop()) - self.oy - clear
                        x1, y1 = TO(bb.GetRight()) - self.ox + clear, TO(bb.GetBottom()) - self.oy + clear
                        for i, j, p in cells(bb, clear):
                            if x0 <= i * G <= x1 and y0 <= j * G <= y1:
                                keep[j * nx + i] = 1
            spec = {"name": nm, "mode": "links", "plane_net": self.codes[net],
                    "outline": bytes(outline), "keepout": bytes(keep),
                    "link_max": PLANE_LINK_MAX, "min_neck": PLANE_MIN_NECK, "clearance": clear}
            antipad = None
            if self.classes:                # class mode: the knock-outs KiCad's filler makes
                antipad = self._antipads(main, lid)
                spec.update(clearance=None, antipad=antipad)
            out.append(spec)
            self.inner_planes.setdefault(net, []).append(lid)
            self.plane_info.append({"layer": nm, "net": net, "zones": [z.GetZoneName() for z in own],
                                    "clearance": spec["clearance"], "antipad": antipad,
                                    "outline_clearance": clear, "outline_cells": sum(outline),
                                    "keepout_cells": sum(keep), "keepout_from": others,
                                    "link_max": PLANE_LINK_MAX, "min_neck": PLANE_MIN_NECK})
        return out

    def _antipads(self, zone, lid):
        """Class mode, layers="planes": {class: antipad mm} of the plane of zone on KiCad layer
        lid, as KiCad's zone filler knocks a via out: max(via_dia / 2 + c, drill / 2 +
        hole_clearance), c the clearance KiCad's rules give between the zone and copper of a
        net of that class (the larger of the two items' own clearances, which the rule file's
        custom rules set: they override the zone's local clearance and the net classes).  The
        zone's local clearance (BR-02-68: 0.2 mm) would make the router's antipad larger than
        KiCad's (0.425 mm against 0.35 mm), and a larger antipad hides pockets of copper that
        planes.py counts.  Track and pad cuts keep the class clearance (README "Links layers and
        planes")."""
        hc = self.class_rules["hole_clearance"]
        cz = TO(zone.GetOwnClearance(lid))
        out = {}
        for k, row in sorted(self.classes.items()):
            nets = sorted(n for n in self.codes if self.cls.get(n) == k)
            c = row["clearance"]
            if nets:
                t = pcbnew.PCB_TRACK(self.board)
                t.SetNet(self.netinfo[nets[0]])
                t.SetLayer(lid)
                t.SetWidth(MM(row["track"]))
                _PROBES.append(t)
                c = max(TO(t.GetOwnClearance(lid)), cz)
            out[k] = round(max(row["via_dia"] / 2 + c, row["drill"] / 2 + hc), 6)
        return out

    def radii(self, width, clear=None):
        c = self.clear if clear is None else clear
        big = max(self.track_wide, self.via_dia)
        return _rc(width / 2 + c + self.track / 2, self.G), _rc(width / 2 + c + big / 2, self.G)

    def wide(self, name):
        return self.net.get(name, (self.track, 0))[0] > self.track + 1e-6

    def extra(self, name):
        if self.classes:                    # class mode: the class sets the clearance
            return 0
        c = self.net.get(name, (0, self.clear))[1]
        return int(math.ceil(round((c - self.clear) / self.G, 6))) if c > self.clear + 1e-6 else 0

    # -- reading the board ------------------------------------------------------------------
    def cell(self, x, y):
        return int(round((x - self.ox) / self.G)), int(round((y - self.oy) / self.G))

    def _outside(self, poly):
        """Cells outside a non-rectangular outline are blocked (the router's own frame covers the
        box); a board within 1 % of its box is taken as the box (pcblib)."""
        if abs(poly.Area() / 1e12 - self.bw * self.bh) < 0.01 * self.bw * self.bh:
            return
        r, nx, G = self.r, self.nx, self.G
        m = [_rc(self.edge + self.track / 2, G), _rc(self.edge + max(self.track_wide, self.via_dia) / 2, G)]
        out = []
        for j in range(self.ny):
            row = [not poly.Contains(pcbnew.VECTOR2I(MM(self.ox + i * G), MM(self.oy + j * G))) for i in range(nx)]
            out.append(row)
            i = 0
            while i < nx:
                if row[i]:
                    k = i
                    while k + 1 < nx and row[k + 1]:
                        k += 1
                    for layer in range(self.nl):
                        r.block_cells(layer, i, j, k, j)
                    i = k + 1
                else:
                    i += 1
        for j in range(self.ny):
            for i in range(nx):
                if out[j][i] and any(0 <= j + dj < self.ny and 0 <= i + di < nx and not out[j + dj][i + di]
                                     for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1))):
                    for layer in range(self.nl):
                        r.claim_disc(gridrouter.BLOCK, layer, i, j, m[0], m[1])
                    # GAP: pcblib also sets r.novia here (block_vias)

    def _zones(self):
        """Copper zones by net (plane nets); rule-area keep-outs blocked in the grid.  Zones are
        unfilled, so that KiCad's connectivity (clusters) sees tracks and vias only; run() fills
        them again after routing."""
        planes, r, G = {}, self.r, self.G
        t_m, v_m = max(self.track, self.track_wide) / 2, self.via_dia / 2
        for z in self.board.Zones():
            layers = list(z.GetLayerSet().CuStack())
            if z.GetIsRuleArea():
                bb = z.GetBoundingBox()
                i0, j0 = self.cell(TO(bb.GetLeft()) - v_m - t_m, TO(bb.GetTop()) - v_m - t_m)
                i1, j1 = self.cell(TO(bb.GetRight()) + v_m + t_m, TO(bb.GetBottom()) + v_m + t_m)
                ol = z.Outline()
                for j in range(max(0, j0), min(self.ny - 1, j1) + 1):
                    for i in range(max(0, i0), min(self.nx - 1, i1) + 1):
                        p = pcbnew.VECTOR2I(MM(self.ox + i * G), MM(self.oy + j * G))
                        if z.GetDoNotAllowTracks() and ol.Collide(p, MM(t_m)):
                            for k, l in enumerate(self.kid):
                                if l in layers:
                                    r.block_cells(k, i, j, i, j)
                        if z.GetDoNotAllowVias() and ol.Collide(p, MM(v_m)):
                            # GAP: pcblib writes r.novia; a via needs the W level free on every
                            # layer, so blocking W keeps vias out (and wide tracks too)
                            for k in range(self.nl):
                                r.block_cells(k, i, j, i, j, levels=(1,))
                continue
            z.UnFill()
            name = z.GetNetname()
            if name in self.codes:
                planes.setdefault(name, []).append(z)
        return planes

    def _on_plane(self, name, layer_ids, pos):
        return any(l in z.GetLayerSet().CuStack() and z.Outline().Contains(pos)
                   for z in self.planes.get(name, ()) for l in layer_ids)

    def _pads(self):
        r = self.r
        self.pad_info = []          # (name, code, layers, cx, cy, bbox, label, pad)
        for fp in self.board.GetFootprints():
            ref = fp.GetReference()
            for pad in fp.Pads():
                name = pad.GetNetname()
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:     # through-hole: every layer
                    layers = tuple(range(self.nl))
                else:
                    layers = tuple(k for k, l in enumerate(self.kid) if pad.IsOnLayer(l))
                b = pad.GetBoundingBox()
                x0, y0 = TO(b.GetLeft()) - self.ox, TO(b.GetTop()) - self.oy
                x1, y1 = TO(b.GetRight()) - self.ox, TO(b.GetBottom()) - self.oy
                c = pad.GetPosition()
                cx, cy = TO(c.x) - self.ox, TO(c.y) - self.oy
                if not layers:
                    if pad.GetDrillSize().x > 0:            # a bare hole: no via or track over it
                        d = self.clear
                        r.block_rect(x0 - d, y0 - d, x1 + d, y1 + d)
                    continue
                code = self.codes.get(name) if name else None
                if code is None:
                    code, self.free = self.free, self.free + 1
                r.add_pad(code, layers, cx, cy, x0, y0, x1, y1, self.extra(name) if name else 0)
                self.pad_info.append((name, code, layers, cx, cy, (x0, y0, x1, y1),
                                      "%s.%s" % (ref, pad.GetNumber()), pad))

    # -- the escape planner ---------------------------------------------------------------------
    def _part(self, fp):
        """The escape.Part of footprint fp, read from the board (see the module text), and its
        pads [(label, net, layers, box)] for the caller's own checks."""
        ref = fp.GetReference()
        G = self.G
        mine = [pi for pi in self.pad_info if pi[6].split(".")[0] == ref]
        if not mine:
            raise ValueError("escape: footprint %s has no pads on the router's layers" % ref)
        nums = collections.Counter(pi[7].GetNumber() for pi in mine)
        fc = fp.GetPosition()
        fcx, fcy = TO(fc.x) - self.ox, TO(fc.y) - self.oy
        lid = {l: k for k, l in enumerate(self.kid)}

        def esc(pi, owner=""):
            name, code, layers, cx, cy, (x0, y0, x1, y1), label, pad = pi
            try:
                shape = str(pad.GetShape(pcbnew.F_Cu))
            except Exception:
                shape = "rect"
            # this part's pad with no net: net 0 (skipped); another part's: its router net
            return escape.EscPad(label.split(".", 1)[1], code if (name or owner) else 0, (cx, cy),
                                 (x1 - x0, y1 - y0), shape=shape, layers=tuple(layers),
                                 nc=(not name or name.startswith("unconnected-")), ref=owner)
        sig, exposed, holes = [], [], []
        for pi in mine:
            pad = pi[7]
            box = pi[5]
            central = box[0] <= fcx <= box[2] and box[1] <= fcy <= box[3]
            if nums[pad.GetNumber()] > 1 or central:
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
                    holes.append(esc(pi, ref))
                else:
                    exposed.append(esc(pi))
            else:
                sig.append(esc(pi))
        sig.sort(key=lambda p: (len(p.pin), p.pin))
        # the body: the F.Fab (or B.Fab) outline's box, else the courtyard's
        body = None
        for layer in (pcbnew.F_Fab, pcbnew.B_Fab, pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            items = [g for g in fp.GraphicalItems() if g.GetLayer() == layer]
            if items:
                bbs = [g.GetBoundingBox() for g in items]
                body = (min(TO(bb.GetLeft()) for bb in bbs) - self.ox, min(TO(bb.GetTop()) for bb in bbs) - self.oy,
                        max(TO(bb.GetRight()) for bb in bbs) - self.ox, max(TO(bb.GetBottom()) for bb in bbs) - self.oy)
                break
        reach = float(self.o["escape_reach"])
        bx0 = min(pi[5][0] for pi in mine) - reach - 2.5
        by0 = min(pi[5][1] for pi in mine) - reach - 2.5
        bx1 = max(pi[5][2] for pi in mine) + reach + 2.5
        by1 = max(pi[5][3] for pi in mine) + reach + 2.5
        near = lambda b: b[2] >= bx0 and b[0] <= bx1 and b[3] >= by0 and b[1] <= by1
        others, two_pad = [], collections.defaultdict(list)
        for pi in self.pad_info:
            owner = pi[6].split(".")[0]
            if owner == ref or not near(pi[5]):
                continue
            others.append(esc(pi, owner))
            two_pad[owner].append(pi)
        # series parts: the nearest pad of the pin's net on a part with two pads
        counts = collections.Counter(pi[6].split(".")[0] for pi in self.pad_info)
        series = {}
        for p in sig:
            if not p.net or p.nc:
                continue
            best = None
            for owner in sorted(two_pad):
                if counts[owner] != 2:
                    continue
                for pi in two_pad[owner]:
                    if pi[1] == p.net:
                        d = math.hypot(pi[3] - p.centre[0], pi[4] - p.centre[1])
                        if d <= SERIES_DIST and (best is None or (d, pi[6]) < best[0]):
                            best = ((d, pi[6]), pi, owner)
            if best is not None:
                series[p.pin] = esc(best[1], best[2])
        # the board's copper near the part; the pins it already reaches
        copper, done = [], []
        tracks = list(self.board.GetTracks())
        by_pin = {p.pin: p for p in sig}
        for t in tracks:
            name = t.GetNetname()
            code = self.codes.get(name)
            if code is None:
                continue
            if t.Type() == pcbnew.PCB_VIA_T:
                c = t.GetPosition()
                a = (TO(c.x) - self.ox, TO(c.y) - self.oy)
                item = escape.Copper("via", code, a, a, TO(t.GetWidth(pcbnew.F_Cu)), None,
                                     TO(t.GetDrillValue()), "%s via" % name)
                pts = [c]
            else:
                if t.GetLayer() not in lid:
                    continue
                s, e = t.GetStart(), t.GetEnd()
                item = escape.Copper("segment", code, (TO(s.x) - self.ox, TO(s.y) - self.oy),
                                     (TO(e.x) - self.ox, TO(e.y) - self.oy), TO(t.GetWidth()),
                                     lid[t.GetLayer()], None, "%s track" % name)
                pts = [s, e]
            if near((min(item.a[0], item.b[0]), min(item.a[1], item.b[1]),
                     max(item.a[0], item.b[0]), max(item.a[1], item.b[1]))):
                copper.append(item)
            for pi in mine:
                pin = pi[6].split(".", 1)[1]
                if pin in by_pin and pi[0] == name and pin not in done and \
                        any(pi[7].HitTest(q) for q in pts):
                    done.append(pin)
        names = {c: n for n, c in self.codes.items()}
        classes = {}
        if not self.classes:                # legacy mode: the per-net widths and clearances
            classes[None] = {"track": self.track, "clearance": self.clear, "via_dia": self.via_dia,
                             "drill": self.via_drill}
            for n, (w, c) in self.net.items():
                classes[self.codes[n]] = {"track": w, "clearance": c, "via_dia": self.via_dia,
                                          "drill": self.via_drill}
        part = escape.Part(
            ref, sig, rotation=fp.GetOrientationDegrees(), body=body, exposed=exposed,
            exposed_nets=tuple(sorted(set(p.net for p in exposed if p.net))), series=series,
            classes=classes, names=names,
            no_via=tuple(sorted(self.codes[n] for n in self.no_via if n in self.codes)),
            plane_nets=tuple(sorted(self.codes[n] for n in self.planes)),
            done=tuple(done), others=others + holes, copper=copper, reach=reach)
        pads = [(pi[6], pi[1], tuple(pi[2]), pi[5]) for pi in self.pad_info
                if pi[6].split(".")[0] == ref or near(pi[5])]
        return part, pads

    def _escape(self, ref):
        """Plan and apply the escape of footprint ref (see the module text)."""
        fps = [f for f in self.board.GetFootprints() if f.GetReference() == ref]
        if len(fps) != 1:
            raise ValueError("escape: %d footprints named %s" % (len(fps), ref))
        t0 = time.time()
        part, pads = self._part(fps[0])
        plan = escape.plan(self.r, part)
        secs = time.time() - t0
        rep = {"report": plan.report(), "text": plan.text(), "seconds": round(secs, 2),
               "series": {p: "%s.%s" % (s.ref, s.pin) for p, s in sorted(part.series.items())},
               "done": list(part.done), "body": part.body, "exposed": len(part.exposed),
               "signal_pads": len(part.pads),
               "others": len(part.others), "copper": len(part.copper)}
        if self.check is not None:
            rep["check"] = self.check(self, plan, part, pads)
        mode = self.o["escape_mode"]
        got = plan.apply(self.r, mode)
        rep["applied"] = {"mode": mode, "pieces": sum(len(v) for v in got["pieces"].values()),
                          "reservations": len(got["reservations"]), "committed": len(got["committed"])}
        # the fixed pieces go on the board too (KiCad's connectivity, DRC); not laid again
        r, ox, oy = self.r, self.ox, self.oy
        pt = lambda x, y: pcbnew.VECTOR2I(MM(ox + x), MM(oy + y))
        for pin in sorted(got["pieces"], key=lambda s: (len(s), s)):
            for pid in got["pieces"][pin]:
                kind, net, layer, x0, y0, x1, y1, w, drill = r.fixed[pid]
                if kind == "via":
                    t = pcbnew.PCB_VIA(self.board)
                    t.SetViaType(pcbnew.VIATYPE_THROUGH)
                    t.SetPosition(pt(x0, y0))
                    t.SetLayerPair(self.kid[0], self.kid[-1])
                    t.SetDrill(MM(drill))
                    t.SetWidth(self.kid[0], MM(w))
                else:
                    t = pcbnew.PCB_TRACK(self.board)
                    t.SetStart(pt(x0, y0))
                    t.SetEnd(pt(x1, y1))
                    t.SetWidth(MM(w))
                    t.SetLayer(self.kid[layer])
                t.SetNet(self.netinfo[self.names[net]])
                self.board.Add(t)
                self._planned_items.append(t)
                self.planned[t.m_Uuid.AsString()] = pid
        self.escapes[ref] = rep
        self.plans[ref] = (plan, part, pads)

    def _existing(self):
        """Copper already on the board (after a strip, none) is fixed copper of its net, laid
        with add_fixed_segment / add_fixed_via (README "Fixed copper"; an arc as its two chords
        start-mid and mid-end).  self.pieces[id(item)] = its piece ids; self.track_cells[id(item)]
        = their centre-line cells, which join the item's cluster."""
        r = self.r
        self.track_cells = collections.defaultdict(set)
        self.pieces = {}
        self.existing = list(self.board.GetTracks())
        lid = {l: k for k, l in enumerate(self.kid)}
        for t in self.existing:
            name = t.GetNetname()
            pid = self.planned.get(t.m_Uuid.AsString())
            if pid is not None:             # the escape planner's fixed piece, laid already
                self.pieces[id(t)] = [pid]
                self.track_cells[id(t)].update(r.fixed_cells(pid))
                continue
            code = self.codes.get(name)
            if code is None:
                code, self.free = self.free, self.free + 1
            pids = []
            try:
                if t.Type() == pcbnew.PCB_VIA_T:
                    p = t.GetPosition()
                    pids.append(r.add_fixed_via(code, TO(p.x) - self.ox, TO(p.y) - self.oy,
                                                TO(t.GetWidth(pcbnew.F_Cu)), TO(t.GetDrillValue())))
                else:
                    layer = lid.get(t.GetLayer())
                    if layer is None:
                        continue        # GAP: copper on a layer the router does not have
                    pts = [(TO(t.GetStart().x), TO(t.GetStart().y))]
                    if t.Type() == pcbnew.PCB_ARC_T:
                        pts.append((TO(t.GetMid().x), TO(t.GetMid().y)))
                    pts.append((TO(t.GetEnd().x), TO(t.GetEnd().y)))
                    for a, b in zip(pts, pts[1:]):
                        pids.append(r.add_fixed_segment(code, layer, a[0] - self.ox, a[1] - self.oy,
                                                        b[0] - self.ox, b[1] - self.oy, TO(t.GetWidth())))
            except ValueError as e:     # off the grid: the outline's box holds the copper
                self.notes.append("fixed copper not laid (%s %s): %s" % (name, t.m_Uuid.AsString(), e))
            self.pieces[id(t)] = pids
            for pid in pids:
                self.track_cells[id(t)].update(r.fixed_cells(pid))

    def _clusters(self):
        """{net: [(pad indexes, fixed piece ids, island)]} (pcblib.Driver._clusters): pads joined
        by existing copper (KiCad's connectivity) are one cluster; existing copper that reaches
        no pad is an island, (label, bbox)."""
        clusters = {}
        self.cluster_split = []
        self.board.BuildConnectivity()
        conn = self.board.GetConnectivity()
        uuid_of = {pi[7].m_Uuid.AsString(): k for k, pi in enumerate(self.pad_info)}
        parent = list(range(len(self.pad_info)))

        def root(k):
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k
        pids_of = collections.defaultdict(set)
        tracks_by_uuid = {t.m_Uuid.AsString(): t for t in self.existing}
        reached = set()
        for k, pi in enumerate(self.pad_info):
            if not pi[0] or pi[0] not in self.codes or not self.existing:
                continue
            for item in conn.GetConnectedItems(pi[7]):
                cls = type(item).__name__
                if cls == "PAD":
                    k2 = uuid_of.get(item.m_Uuid.AsString())
                    if k2 is not None:
                        parent[root(k2)] = root(k)
                elif cls in ("PCB_TRACK", "PCB_VIA", "PCB_ARC"):
                    u = item.m_Uuid.AsString()
                    t = tracks_by_uuid.get(u)
                    if t is not None:
                        reached.add(u)
                        pids_of[k].update(self.pieces[id(t)])
        groups = collections.OrderedDict()
        for k, pi in enumerate(self.pad_info):
            if pi[0] and pi[0] in self.codes:
                groups.setdefault(root(k), []).append(k)
        for members in groups.values():
            name = self.pad_info[members[0]][0]
            pids = set()
            for k in members:
                pids |= pids_of.get(k, set())
            clusters.setdefault(name, []).append((members, pids, None))
        left = [t for t in self.existing if t.m_Uuid.AsString() not in reached and self.track_cells[id(t)]
                and t.GetNetname() in clusters and t.GetNetname() not in self.planes]
        seen = set()
        for t in left:
            if id(t) in seen:
                continue
            group, todo = [], [t]
            seen.add(id(t))
            while todo:
                cur = todo.pop()
                group.append(cur)
                for item in conn.GetConnectedItems(cur):
                    o = tracks_by_uuid.get(item.m_Uuid.AsString()) \
                        if type(item).__name__ in ("PCB_TRACK", "PCB_VIA", "PCB_ARC") else None
                    if o is not None and id(o) not in seen and o.m_Uuid.AsString() not in reached:
                        seen.add(id(o))
                        todo.append(o)
            cells, pids = set(), set()
            for o in group:
                cells |= self.track_cells[id(o)]
                pids.update(self.pieces[id(o)])
            first = sorted(cells)[0][1]
            x, y = first % self.nx * self.G, first // self.nx * self.G
            xs = [(idx % self.nx) * self.G for _, idx in cells]
            ys = [(idx // self.nx) * self.G for _, idx in cells]
            label = "%s copper at %.2f %.2f" % (t.GetNetname(), x + self.ox, y + self.oy)
            clusters[t.GetNetname()].append(([], pids, (label, (min(xs), min(ys), max(xs), max(ys)))))
        return clusters

    def _pad_cells(self, pi, every=False, copper=False):
        """Usable cells of a pad: inside it and not in a neighbour's clearance; the centre when
        usable, unless every (reads the live T grid).  copper: every cell inside the pad,
        usable or not (where its copper is, for r.cluster's touch test)."""
        r, nx, G = self.r, self.nx, self.G
        code, layers, cx, cy, (x0, y0, x1, y1) = pi[1], pi[2], pi[3], pi[4], pi[5]
        cells = []
        for j in range(int(y0 / G) + 1, int(y1 / G) + 1):
            for i in range(int(x0 / G) + 1, int(x1 / G) + 1):
                if x0 < i * G < x1 and y0 < j * G < y1:
                    for layer in layers:
                        if copper or r.T[layer][j * nx + i] in (0, code):
                            cells.append((layer, j * nx + i))
        if copper:
            return cells
        mid = [c for c in cells if abs((c[1] % nx) * G - cx) < G * 0.75 and abs((c[1] // nx) * G - cy) < G * 0.75]
        return cells if every else mid or cells

    def _entries(self, name, groups):
        """route_net pad entries [x, y, layers, cells, label, bbox, pad indexes] of a net, one
        per KiCad cluster (_clusters): its pads' cells (_pad_cells) and its fixed pieces'
        centre-line cells, where route_net joins them (README "Fixed copper").  Each cluster
        with copper is also put through r.cluster (_check_cluster): a cluster it does not give
        back as one group is counted in self.cluster_split."""
        r, code = self.r, self.codes[name]
        entries = []
        for members, pids, island in groups:
            cells = set()
            for k in members:
                cells.update(self._pad_cells(self.pad_info[k]))
            for pid in pids:
                cells.update(r.fixed_cells(pid))
            if pids:
                self._check_cluster(name, code, members, pids)
            layers = tuple(sorted(set(l for l, _ in cells) |
                                  set(l for k in members for l in self.pad_info[k][2])))
            cells = sorted(cells)
            if island:
                label, bbox = island
                p = r.fixed[min(pids)]
                entries.append([(p[3] + p[5]) / 2, (p[4] + p[6]) / 2, layers, cells, label, bbox, []])
                continue
            p0 = self.pad_info[members[0]]
            boxes = [self.pad_info[k][5] for k in members]
            bbox = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes),
                    max(b[3] for b in boxes))
            entries.append([p0[3], p0[4], layers, cells, p0[6], bbox, members])
        return entries

    def _check_cluster(self, name, code, members, pids):
        """r.cluster on one KiCad cluster (see _entries).  Pads whose boxes overlap are one unit
        first (KiCad joins overlapping pads, r.cluster joins pads only through pieces; an exposed
        pad made of several overlapping pads, U2.49 of KA-1, is one piece of copper), with the
        cells and layers of all of them.  The cells are every cell of the copper (_pad_cells
        copper=True): a fixed piece that ends on a pad's edge (the escape planner's exposed-pad
        joins) touches the pad there even where the cells are in a neighbour's clearance, as
        KiCad's connectivity has it.  More than one group back is a split."""
        boxes = [self.pad_info[k][5] for k in members]
        parent = list(range(len(members)))

        def root(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for a in range(len(members)):
            for b in range(a + 1, len(members)):
                x, y = boxes[a], boxes[b]
                if x[0] <= y[2] and y[0] <= x[2] and x[1] <= y[3] and y[1] <= x[3]:
                    parent[root(b)] = root(a)
        units = collections.OrderedDict()
        for a, k in enumerate(members):
            units.setdefault(root(a), []).append(k)
        pads = []
        for ks in units.values():
            pi = self.pad_info[ks[0]]
            layers = sorted(set(l for k in ks for l in self.pad_info[k][2]))
            cells = sorted(set(c for k in ks for c in self._pad_cells(self.pad_info[k], copper=True)))
            pads.append([pi[3], pi[4], layers, cells, pi[6]])
        got = self.r.cluster(code, pads + sorted(pids))
        if len(got) > 1:
            self.cluster_split.append((name, [g[4] for g in got]))

    # -- routing ------------------------------------------------------------------------
    def order(self, pads_of):
        """pcblib's queue with no floor plan: named nets, critical nets (no-via or length rule),
        then the others; each group longest first (by pad span), ties by name."""
        def span(name):
            ps = pads_of[name]
            return max(p[0] for p in ps) - min(p[0] for p in ps) + max(p[1] for p in ps) - min(p[1] for p in ps)
        self.span = span
        left = set(pads_of)
        named = [n for n in self.o["order"] if n in left]
        left -= set(named)
        critical = sorted((n for n in left if n in self.no_via or n in self.max_length), key=lambda n: (-span(n), n))
        left -= set(critical)
        rest = sorted(left, key=lambda n: (-span(n), n))
        self.groups = (("named", named), ("critical", critical), ("other", rest))
        return named + critical + rest

    def route(self, name, queue):
        """route_net for one net; logs (name, rips before, rips after, rip_budget warnings given,
        queue length during the call) in self.calls (other kinds, such as rip_cycle, are in the
        report's warnings only)."""
        r = self.r
        before, nw = r.rips, len(r.warnings)
        ripped = r.route_net(self.codes[name], name, self.pads_of[name], self.wide(name), self.extra(name))
        self.calls.append((name, before, r.rips, sum(1 for w in r.warnings[nw:] if w[0] == "rip_budget"),
                           len(queue)))
        return ripped

    def run(self):
        t0 = time.time()
        r = self.r
        self.pads_of, self.calls = {}, []
        drops = []
        for name in sorted(self.clusters):
            entries = self._entries(name, self.clusters[name])
            if name in self.planes:
                inner = self.inner_planes.get(name) if self.o["drop_all"] else None
                for e in entries:
                    if inner:               # drop_all: only the inner planes count
                        on = any(self._on_plane(name, [l for l in self.pad_info[k][7].GetLayerSet().CuStack()
                                                       if l in inner], self.pad_info[k][7].GetPosition())
                                 for k in e[6])
                        on = on or any(t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == name and
                                       self._on_plane(name, inner, t.GetPosition())
                                       for t in self.existing if self.track_cells[id(t)] & set(e[3]))
                        if not on and e[6]:
                            drops.append((name, e))
                        continue
                    on = any(self._on_plane(name, list(self.pad_info[k][7].GetLayerSet().CuStack()),
                                            self.pad_info[k][7].GetPosition()) for k in e[6])
                    on = on or any(t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == name and
                                   self._on_plane(name, list(self.board.GetEnabledLayers().CuStack()), t.GetPosition())
                                   for t in self.existing if self.track_cells[id(t)] & set(e[3]))
                    if not on and e[6]:
                        drops.append((name, e))
                continue
            if len(entries) > 1:
                self.pads_of[name] = entries
        # 1. plane nets: a stub and a via from each piece that does not touch its zone; the
        # pieces of a net share their vias (pcblib.Driver.run)
        joined_of = {}
        for t in self.existing:
            if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() in self.planes:
                joined_of.setdefault(t.GetNetname(), set()).update(self.track_cells[id(t)])
        if not self.o["route"]:             # route=0: the escapes alone
            self.drops = self.drop_failed = 0
            r.snapshot()
            self.via_sites = None
            self.queue = []
            self.seconds = time.time() - t0
            return self.seconds
        self.drops = len(drops)
        # drop_all, an inner plane's net: each drop ends on a new via of its own (no joining)
        # and its track is at most PLANE_DROP_MAX mm (cost 10 per cell, more off the straight)
        cap = max(0, int(10 * PLANE_DROP_MAX / self.G) - 70)
        for name, e in sorted(drops, key=lambda d: (d[0], d[1][0], d[1][1])):
            own = self.o["drop_all"] and name in self.inner_planes
            joined = set() if own else joined_of.setdefault(name, set())
            # GAP: pcblib masks r.novia where a via would miss a partial plane's zones
            if not r.drop_to_plane(self.codes[name], name, e, joined,
                                   max_cost=min(600, cap) if own else 600):
                r.failed.pop()
                r.drop_to_plane(self.codes[name], name, e, joined, max_cost=cap if own else 4000)
        self.drop_failed = len(r.failed)
        r.snapshot()
        self.via_sites = via_sites(self) if self.classes else None
        # 2. signal nets
        queue = self.order(self.pads_of)
        self.queue = list(queue)
        r.queue_remaining = lambda: len(queue)
        while queue:
            name = queue.pop(0)
            for v in self.route(name, queue):
                if v not in queue:
                    queue.append(v)
        # 3. settle: failed nets ripped and routed again, up to three rounds (pcblib.settle)
        for _ in range(int(self.o["settle"])):
            again = sorted(set(f[0] for f in r.failed if f[0] in self.pads_of))
            if not again:
                break
            queue[:] = again
            while queue:
                name = queue.pop(0)
                r.rip(self.codes[name])
                r.log.pop(name, None)
                for v in self.route(name, queue):
                    if v not in queue:
                        queue.append(v)
        self.seconds = time.time() - t0
        return self.seconds

    def emit(self):
        return gridrouter.kicad.emit(self.board, self.r, self.netinfo, self.names, pcbnew,
                                     origin=(self.ox, self.oy), via_dia=self.via_dia, via_drill=self.via_drill)


def via_sites(d, ref="U2", margin=1.0):
    """Class mode: the cells within margin mm of footprint ref's pads where a via of the
    smallest via size fits, with its own no-via plane and with the plane of the largest via
    (what one no-via grid sized for the largest via would allow), for a net with no copper.
    None if the board has no such footprint or one via size only."""
    r = d.r
    ct = r._ct
    if ct is None or ct.nplanes < 2:
        return None
    boxes = [pi[5] for pi in d.pad_info if pi[6].split(".")[0] == ref]
    if not boxes:
        return None
    small = min(ct.names, key=lambda n: (ct.cls[n]["via_dia"], ct.cls[n]["drill"], n))
    c = ct.cls[small]
    big = max(range(ct.nplanes), key=lambda s: ct.planes[s])
    G = d.G
    x0 = min(b[0] for b in boxes) - margin
    y0 = min(b[1] for b in boxes) - margin
    x1 = max(b[2] for b in boxes) + margin
    y1 = max(b[3] for b in boxes) + margin
    net = d.free + 1000                     # a net with no claims anywhere
    own = largest = cells = 0
    for j in range(max(0, int(y0 / G)), min(d.ny - 1, int(y1 / G) + 1) + 1):
        for i in range(max(0, int(x0 / G)), min(d.nx - 1, int(x1 / G) + 1) + 1):
            idx = j * d.nx + i
            cells += 1
            own += r._L.rt_via_ok_nv(r._r, idx, net, c["via_level"], c["plane"]) == 1
            largest += r._L.rt_via_ok_nv(r._r, idx, net, c["via_level"], big) == 1
    return {"ref": ref, "class": small, "via": [c["via_dia"], c["drill"]],
            "largest_via": list(ct.planes[big]), "cells": cells, "own_plane": own,
            "largest_plane": largest}


def router_layers(layers, inner="none"):
    """The Router layers= list of the layers option (see the module text), or None."""
    if layers is None:
        return None
    if isinstance(layers, int):
        n = layers
        if n == 2:
            return None
        names = gridrouter.default_layer_names(n)
        return [{"name": nm} if k in (0, n - 1) else {"name": nm, "mode": inner}
                for k, nm in enumerate(names)]
    return [dict(x) for x in layers]


def run_drc(board_path, report_path):
    """kicad-cli DRC with the zones poured again and saved; the parsed JSON."""
    cmd = [kicad_cli(), "pcb", "drc", "--format", "json", "--severity-all", "--refill-zones", "--save-board",
           "-o", report_path, board_path]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if not os.path.isfile(report_path):
        raise RuntimeError("kicad-cli pcb drc wrote no report:\n" + res.stdout + res.stderr)
    with open(report_path, encoding="utf-8") as f:
        return json.load(f)


def run_planes(planes_py, board_path, plant=False):
    """The original planes.py on a board, in this (KiCad's) Python: {"rc", "passed", "fail",
    "lines"}.  With plant=True it plants a neck and an inner track first; it must then fail."""
    cmd = [sys.executable, planes_py, board_path] + (["--plant"] if plant else [])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         cwd=os.path.dirname(board_path))
    lines = [l for l in res.stdout.splitlines() if l.strip()]
    fail = []
    if "FAIL:" in lines:
        fail = [l.strip() for l in lines[lines.index("FAIL:") + 1:]]
    return {"rc": res.returncode, "passed": res.returncode == 0, "fail": fail, "lines": lines,
            "stderr": [l for l in res.stderr.splitlines() if "wxApp" not in l][-5:]}


def run(copy_name, out_dir, opts=None, log=print, root=None, planes=True, edit=None, check=None):
    """Steps a to g for one copy set; returns the report dict (also written to out_dir).
    edit(board), if given, changes the loaded copy before the router reads it; what it returns
    is the report's "edit".  check(driver, plan, part, pads), if given, is called after each
    escape plan, before it is applied; what it returns is the report's escape[ref]["check"]."""
    root = root or ka_dir()
    if not root:
        raise RuntimeError("GRIDROUTER_KA_DIR is not set or not a folder")
    opts = dict(opts or {})
    work = os.path.join(out_dir, "board")
    board_path = copy_set(copy_name, work, root)
    stem = os.path.splitext(board_path)[0]
    stripped = kifiles.strip_copper(board_path) if COPY_SETS[copy_name]["strip"] else 0
    board = pcbnew.LoadBoard(board_path)
    edited = edit(board) if edit else None
    t0 = time.time()
    d = Driver(board, stem + ".kicad_pro", stem + ".kicad_dru", opts, log, check=check)
    setup_s = time.time() - t0
    d.run()
    r = d.r
    n_seg, n_via = d.emit()
    segs, vias = r.routes()
    routed_mm = sum(math.hypot(s[3] - s[1], s[4] - s[2]) for s in segs)
    board.BuildConnectivity()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(board_path, board)
    drc = run_drc(board_path, os.path.join(out_dir, "drc.json"))
    copper = kifiles.board_copper(board_path)
    track_mm = sum(math.hypot(t[2][0] - t[1][0], t[2][1] - t[1][1]) for t in copper["tracks"]) / 1e6
    viol = collections.Counter(v.get("type", "?") for v in drc.get("violations", []))
    reasons = r.failure_reasons()
    # widths laid per folded class, against the width each class asks for
    laid = collections.defaultdict(collections.Counter)
    for s in segs:
        name = d.names.get(s[6])
        if name:
            laid[d.cls[name]][round(s[5], 4)] += 1
    rep = {
        "copy_set": copy_name, "options": {k: v for k, v in d.o.items()}, "stripped": stripped,
        "board": os.path.relpath(board_path, out_dir),
        "grid": {"nx": d.nx, "ny": d.ny, "cell": d.G, "origin": [d.ox, d.oy]},
        "rules": {"track": d.track, "track_wide": d.track_wide, "clearance": d.clear, "via": [d.via_dia, d.via_drill],
                  "edge": d.edge, "hole_to_hole": d.hole_to_hole,
                  "router": {k: v for k, v in d.router_args.items()}},
        "class_table": {k: {x: v[x] for x in v if x != "nets"} for k, v in d.table.items()},
        "class_nets": {k: v["nets"] for k, v in d.table.items()},
        "class_widths_laid": {k: {str(w): n for w, n in sorted(c.items())} for k, c in sorted(laid.items())},
        "no_via_nets": d.no_via, "max_length": d.max_length,
        "nets_routed": len(d.pads_of), "plane_nets": sorted(d.planes), "plane_drops": d.drops,
        "plane_drops_failed": d.drop_failed, "existing_copper": len(d.existing),
        "fixed": {"pieces": len(r.fixed), "segments": sum(f[0] == "segment" for f in r.fixed),
                  "vias": sum(f[0] == "via" for f in r.fixed),
                  "cluster_split": [[n, labels] for n, labels in d.cluster_split]},
        "edit": edited,
        "queue": d.queue,
        "router": {"segments": n_seg, "vias": n_via, "routed_mm": round(routed_mm, 1), "rips": r.rips,
                   "max_rips": r.MAX_RIPS, "seconds": round(d.seconds, 1), "setup_seconds": round(setup_s, 1)},
        "failed": [[f[0], f[1], rs[0], rs[1]] for f, rs in zip(r.failed, reasons)],
        "reasons": dict(collections.Counter(rs[0] for rs in reasons)),
        "fallbacks": [list(f) for f in r.fallbacks],
        "warnings": [[k, p] for k, p in r.warnings],
        "calls": [list(c) for c in d.calls],
        "drc": {"unconnected": len(drc.get("unconnected_items", [])), "violations": len(drc.get("violations", [])),
                "by_type": dict(sorted(viol.items()))},
        "board_copper": {"tracks": len(copper["tracks"]), "arcs": len(copper["arcs"]), "vias": len(copper["vias"]),
                         "track_mm": round(track_mm, 1)},
        "gaps": GAPS, "notes": d.notes,
        "escape": d.escapes, "plane_layers": getattr(d, "plane_info", None),
        "layers": list(r.layer_names), "layer_modes": list(r.layer_modes),
    }
    if d.escapes:
        with open(os.path.join(out_dir, "escape.txt"), "w") as f:
            f.write("\n\n".join(e["text"] for _, e in sorted(d.escapes.items())) + "\n")
    if d.classes:
        ct = r._ct
        rep["classes"] = {"levels": len(ct.levels), "planes": [list(p) for p in ct.planes],
                          "zone": ct.zone, "edge": ct.edge, "rules": ct.rules,
                          "radii": {n: {k: ct.cls[n][k] for k in ("level", "via_level", "plane", "rad_track",
                                                                   "rad_via", "rad_space", "pad_margin")}
                                    for n in ct.names}}
        rep["via_sites"] = d.via_sites
        rep["vias_by_size"] = {"%g/%g" % k: n for k, n in sorted(collections.Counter(
            (v[3], v[4]) for v in r.routes(sizes=True)[1]).items())}
    if planes:
        pp = os.path.join(root, PLANES_PY)
        rep["planes"] = run_planes(pp, board_path)
        plant_dir = os.path.join(out_dir, "plant")
        os.makedirs(plant_dir)
        for f in os.listdir(work):
            if f.endswith((".kicad_pcb", ".kicad_pro", ".kicad_dru", ".kicad_prl")):
                shutil.copy(os.path.join(work, f), os.path.join(plant_dir, f))
        rep["planes_plant"] = run_planes(pp, os.path.join(plant_dir, os.path.basename(board_path)), plant=True)
    with open(os.path.join(out_dir, "report.json"), "w") as f:
        json.dump(rep, f, indent=1, sort_keys=True, default=str)
    with open(os.path.join(out_dir, "report.txt"), "w") as f:
        f.write(text_report(rep) + "\n")
    return rep


def text_report(rep):
    rt, drc = rep["router"], rep["drc"]
    lines = [
        "copy set %s%s: %d nets routed, %d plane drops (%d failed), %d copper items kept "
        "(%d fixed pieces; %d clusters r.cluster split)"
        % (rep["copy_set"], " (stripped %d copper items)" % rep["stripped"] if rep["stripped"] else "",
           rep["nets_routed"], rep["plane_drops"], rep["plane_drops_failed"], rep["existing_copper"],
           rep["fixed"]["pieces"], len(rep["fixed"]["cluster_split"])),
        "router: %d segments, %d vias, %.1f mm routed, %d rip-ups of %d, %.1f s routing"
        % (rt["segments"], rt["vias"], rt["routed_mm"], rt["rips"], rt["max_rips"], rt["seconds"]),
        "board after DRC: %d tracks (%.1f mm), %d vias" % (rep["board_copper"]["tracks"], rep["board_copper"]["track_mm"],
                                                           rep["board_copper"]["vias"]),
        "DRC: %d unconnected, %d violations %s" % (drc["unconnected"], drc["violations"], drc["by_type"]),
        "failed pads: %d %s" % (len(rep["failed"]), rep["reasons"]),
        "fallbacks: %d; warnings: %s" % (len(rep["fallbacks"]), [w[0] for w in rep["warnings"]] or "none"),
    ]
    for w in rep["warnings"]:
        lines.append("  warning %s: %s" % (w[0], w[1]))
    if "planes" in rep:
        p, q = rep["planes"], rep["planes_plant"]
        lines.append("planes.py: %s%s; --plant self-check: %s" % (
            "passed" if p["passed"] else "FAILED (exit %d)" % p["rc"],
            "" if p["passed"] else ": " + "; ".join(p["fail"]),
            "fails as it must" if not q["passed"] else "PASSED (the check is blind)"))
    for ref, e in sorted(rep.get("escape", {}).items()):
        lines.append("escape %s (%s, %.1f s): %s%s" % (
            ref, e["applied"]["mode"], e["seconds"], e["report"]["counts"],
            "; crossings %s" % e["report"]["crossings"] if any(e["report"]["crossings"].values()) else ""))
    for k, v in rep["class_widths_laid"].items():
        lines.append("  class %s (asks %.4g mm): laid %s" % (k, rep["class_table"][k]["track"], v))
    if rep.get("classes"):
        lines.append("class mode: %d levels, via sizes %s, vias laid %s" % (
            rep["classes"]["levels"], rep["classes"]["planes"], rep["vias_by_size"]))
        vs = rep.get("via_sites")
        if vs:
            lines.append("via sites around %s (via %s): %d with its own no-via plane, %d with the "
                         "largest via's (%s), of %d cells" % (vs["ref"], vs["via"], vs["own_plane"],
                                                             vs["largest_plane"], vs["largest_via"],
                                                             vs["cells"]))
    return "\n".join(lines)


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    opts = {}
    for flag, key, conv in (("--max-rips", "max_rips", int), ("--cell", "cell", float),
                            ("--order", "order", lambda s: tuple(x for x in s.split(",") if x)),
                            ("--layers", "layers", lambda v: v if v == "planes" else int(v)),
                            ("--inner", "inner", str), ("--classes", "classes", int),
                            ("--escape", "escape", str), ("--escape-mode", "escape_mode", str),
                            ("--route", "route", int), ("--via-pad-dist", "via_pad_dist", float),
                            ("--drop-all", "drop_all", int)):
        if flag in argv:
            v = argv[argv.index(flag) + 1]
            args.remove(v)
            opts[key] = conv(v)
    if len(args) != 2 or args[0] not in COPY_SETS:
        raise SystemExit(__doc__ + "\ncopy sets: " + ", ".join(COPY_SETS))
    if os.path.exists(args[1]):
        raise SystemExit("%s exists; give a new folder" % args[1])
    os.makedirs(args[1])
    rep = run(args[0], args[1], opts)
    print(text_report(rep))
    return 0


if __name__ == "__main__":
    _rc = main(sys.argv[1:])
    # pcbnew's SWIG objects can crash KiCad's Python in its final garbage collection
    # (SIGSEGV in Py_FinalizeEx after the work is done): flush and leave without it
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc if isinstance(_rc, int) else 1)
