# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""Real-board known-answer tests KA-1..KA-7 (plan milestone M1).  Run with `make test-boards`
(KiCad's Python); not part of run_all.py or test-kicad.

The boards are the dongle's second-board evidence folder, found only through the
environment variable GRIDROUTER_KA_DIR.  The KA tests that need it are skipped when it is
unset or not a folder; the tests that need pcbnew are skipped outside KiCad's Python.

  KA-1  BR-02-68 user board, AE1 at its BR-02-69 position and the fixed copper of seven nets
        from the BR-02-69 run board (ka1_edit, input deviations reported); class mode at
        0.05 mm, 4 layers with the GND plane on In1 and the +3V3 plane on In2 (links layers,
        outlines from the zones, the /+3V3_U1 island kept out), U2's escape planned in reserve
        mode: at most 2 unconnected, planes.py passes, 0 track_width violations, the per-pin
        report.  Not met: the test fails, with the figures.
  KA-2  BR-02-62 run board, stripped; class mode at 0.05 mm; U2's escape committed, nothing
        else routed: every pin escaped or refused with an allowed reason, no clearance error
        at the escapes (own geometry and KiCad's DRC), every refusal's causes re-measured
        (ka2_check), the number refused reported.
  KA-3  BR-02-62 run board    class mode (M7): no track_width violations
  KA-4  BR-02-64 run board    class mode (M7): every class net laid at its class width or in
        failures, no track_width violations; via sites around U2 with per-size no-via planes
        against one plane sized for the largest via
  KA-5  (a) the dongle generator of BR-02-62, patched to set queue_remaining, against this
        tree; (b) this driver with max_rips = 20.  Both: the rip_budget warning is given in
        the route_net call whose own rip-up made rips reach max_rips, with the number of
        nets still queued, and every failed pad has a reason.
  KA-6  BR-02-70 user board, its copper kept as fixed copper (M9): the first net (by name) whose
        copper is one chain of 3 or more segments loses both end segments; the middle piece,
        an island by KiCad's connectivity, must be joined, every other item unchanged (UUID,
        start, end, width, layer), 0 unconnected.  Class mode with 0.05 mm cells: the chosen
        net's escape from a 0.4 mm pitch pad runs half a 0.1 mm cell off the grid.
  KA-7  the nested stack-up of the dongle generator (commits/01-ddb0b47) written into a
        trace by kicad_trace.dump_board and read back; malformed ones raise ValueError.

Figures: report.json / report.txt in one folder per run, and figures.json / figures.txt for
all runs, under GRIDROUTER_KA_OUT if set, else a new temporary folder (printed).
"""
import collections
import json
import math
import os
import shutil
import sys
import tempfile
import time
import unittest

from common import HERE  # noqa: F401  (puts the repository and tests/ on sys.path)

try:
    import pcbnew
except ImportError:                     # not KiCad's Python
    pcbnew = None

from boards import kifiles  # noqa: E402

KA_DIR = os.environ.get("GRIDROUTER_KA_DIR")
if pcbnew is None:
    NO_BOARDS = "needs KiCad's Python (pcbnew); run make test-boards"
elif not KA_DIR:
    NO_BOARDS = "GRIDROUTER_KA_DIR is not set (the folder of the KA boards)"
elif not os.path.isdir(KA_DIR):
    NO_BOARDS = "GRIDROUTER_KA_DIR is not a folder: %s" % KA_DIR
else:
    NO_BOARDS = None
if pcbnew is not None:
    from boards import driver, genpcb_ref
from gridrouter import escape  # noqa: E402

# KA-1 and KA-2: class mode at 0.05 mm cells, U2's escape planned.  0.05 mm: U2's 0.4 mm pitch
# pad centres lie on the grid, and every lane between two pads has a row of cells (at 0.1 mm,
# half of them fall between rows: KA-6).  via_pad_dist 0.2: the rule file's via-to-pad rule.
KA1_OPTS = {"classes": 1, "cell": 0.05, "layers": "planes", "escape": "U2", "escape_mode": "reserve",
            "via_pad_dist": 0.2, "drop_all": 1}
KA2_OPTS = {"classes": 1, "cell": 0.05, "escape": "U2", "escape_mode": "commit", "route": 0,
            "via_pad_dist": 0.2}
# KA-1's fixed copper (the owner's decision): these nets' tracks of the BR-02-69 run board
KA1_FIXED = ("/RF_2G", "/RF_50R", "Net-(AE1-A)", "Net-(U2-XTAL_P)", "Net-(U2-XTAL_N)", "/CANH", "/CANL")
KA1_SOURCE = os.path.join("hwtmp", "BR-02-69", "run", "obd2_dongle.kicad_pcb")
# KiCad DRC types that are a clearance error of copper (KA-2: none may come from the escapes)
KA2_DRC = ("clearance", "hole_clearance", "hole_to_hole", "copper_edge_clearance", "shorting_items",
           "tracks_crossing", "items_not_allowed", "track_width", "annular_width", "via_diameter",
           "drill_out_of_range")
KA5_GENPCB_RIPS = 100   # GEN_PCB_RIPS for KA-5 (a): BR-02-62's head run used 352 of its 600
KA5_DRIVER_RIPS = 20    # max_rips for KA-5 (b)
REASONS = {"target_blocked", "no_path", "search_limit", "rips_skipped", "rip_failed"}

_OUT = []
RUNS = {}               # (copy set, options) -> report, shared by the tests of one module run
FIGURES = collections.OrderedDict()


def out_dir():
    if not _OUT:
        d = os.environ.get("GRIDROUTER_KA_OUT")
        if d:
            os.makedirs(d, exist_ok=True)
        else:
            d = tempfile.mkdtemp(prefix="gridrouter-ka-")
        _OUT.append(d)
        print("\nKA figures folder: %s" % d, flush=True)
    return _OUT[0]


def run_board(copy_name, edit=None, check=None, **opts):
    key = (copy_name, tuple(sorted(opts.items())), edit and edit.__name__, check and check.__name__)
    if key not in RUNS:
        tag = copy_name + "".join("-%s%s" % (k, v) for k, v in sorted(opts.items())) + \
            ("-" + edit.__name__ if edit else "") + ("-" + check.__name__ if check else "")
        d = os.path.join(out_dir(), tag)
        if os.path.exists(d):
            d = tempfile.mkdtemp(prefix=tag + "-", dir=out_dir())
        else:
            os.makedirs(d)
        t0 = time.time()
        rep = driver.run(copy_name, d, opts, root=KA_DIR, edit=edit, check=check)
        rep["wall_seconds"] = round(time.time() - t0, 1)
        rep["folder"] = d
        RUNS[key] = rep
        print("\n[%s, %.0f s] %s" % (tag, rep["wall_seconds"], driver.text_report(rep)), flush=True)
    return RUNS[key]


def figures_row(rep):
    return {"copy_set": rep["copy_set"], "max_rips": rep["router"]["max_rips"],
            "unconnected": rep["drc"]["unconnected"], "violations": rep["drc"]["violations"],
            "drc_by_type": rep["drc"]["by_type"], "vias": rep["board_copper"]["vias"],
            "track_mm": rep["board_copper"]["track_mm"], "routing_s": rep["router"]["seconds"],
            "rips": rep["router"]["rips"], "failed": len(rep["failed"]), "reasons": rep["reasons"],
            "fallbacks": len(rep["fallbacks"]), "warnings": [w[0] for w in rep["warnings"]],
            "planes_passed": rep.get("planes", {}).get("passed"),
            "plant_fails": None if "planes_plant" not in rep else not rep["planes_plant"]["passed"],
            "folder": rep["folder"]}


def tearDownModule():
    if not FIGURES:
        return
    d = out_dir()
    with open(os.path.join(d, "figures.json"), "w") as f:
        json.dump(FIGURES, f, indent=1, default=str)
    head = "%-6s %-14s %5s %5s %5s %8s %7s %5s %6s  %s" % (
        "KA", "copy set", "unc", "viol", "vias", "track", "time", "rips", "failed", "DRC by type / notes")
    lines = [head]
    for ka, row in FIGURES.items():
        if "copy_set" not in row:
            lines.append("%-6s %s" % (ka, json.dumps(row, default=str)))
            continue
        lines.append("%-6s %-14s %5d %5d %5d %8.1f %6.1fs %3d/%-3d %4d  %s; reasons %s; planes.py %s" % (
            ka, row["copy_set"], row["unconnected"], row["violations"], row["vias"], row["track_mm"],
            row["routing_s"], row["rips"], row["max_rips"], row["failed"], row["drc_by_type"], row["reasons"],
            "passed" if row["planes_passed"] else "failed"))
    with open(os.path.join(d, "figures.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines) + "\nfigures written to %s" % d, flush=True)


def check_budget_warning(tc, calls, warnings, max_rips, queue_index=None):
    """The rip_budget warning comes in exactly the calls whose own rip-up took rips from below
    max_rips to max_rips, one per such call, with the net's name, rips == max_rips and an
    integer remaining count (equal to the logged queue length when queue_index is given).
    Returns the number of such calls; 0 means the budget was not reached."""
    budget = [w for w in warnings if w[0] == "rip_budget"]
    reached = [c for c in calls if c[1] < max_rips <= c[2]]
    tc.assertEqual([c for c in calls if c[3]], reached, "warnings given in calls that did not reach the budget")
    tc.assertTrue(all(c[3] == 1 for c in reached), "one warning per call that reached the budget")
    tc.assertEqual(len(budget), len(reached))
    for c, (kind, p) in zip(reached, budget):
        tc.assertEqual(p["name"], c[0])
        tc.assertEqual((p["rips"], p["max_rips"]), (max_rips, max_rips))
        tc.assertIsInstance(p["queue_remaining"], int, "no remaining count: %r" % (p,))
        tc.assertGreaterEqual(p["queue_remaining"], 0)
        if queue_index is not None:
            tc.assertEqual(p["queue_remaining"], c[queue_index])
    return len(reached)


def check_reasons(tc, failed, reasons):
    """Every failed entry has a reason: one of the router's, or "caller" for an entry the
    caller appended itself (the dongle's ("time budget", name, queue)).  Returns the
    {reason: count} and the caller entries."""
    tc.assertEqual(len(failed), len(reasons))
    caller = [f for f, r in zip(failed, reasons) if r[0] == "caller"]
    for f, r in zip(failed, reasons):
        if r[0] != "caller":
            tc.assertIn(r[0], REASONS, "%r: unknown reason %r" % (f, r))
            tc.assertTrue(r[1], "%r: reason %s has no detail" % (f, r[0]))
    for f in caller:
        tc.assertEqual(f[0], "time budget", "a failed entry with no router reason: %r" % (f,))
    return dict(collections.Counter(r[0] for r in reasons)), caller


# ---------------------------------------------------------------- the readers (any Python)

class Readers(unittest.TestCase):
    """kifiles: the rule file folded into the class table, on a small project."""
    PRO = {"net_settings": {"classes": [
        {"name": "Default", "track_width": 0.127, "clearance": 0.127, "via_diameter": 0.45, "via_drill": 0.3},
        {"name": "Power", "track_width": 0.5, "clearance": 0.4, "via_diameter": 0.6, "via_drill": 0.3}],
        "netclass_assignments": {"X": "Power"},
        "netclass_patterns": [{"netclass": "Power", "pattern": "/V*"}]},
        "board": {"design_settings": {"rules": {"min_track_width": 0.09, "min_clearance": 0.1}}}}
    DRU = """(version 1)
# a comment (rule "not a rule")
(rule "floor" (condition "A.Type == 'track'") (constraint track_width (min 0.09mm)))
(rule "clear" (constraint clearance (min 0.1mm)))
(rule "Supply" (condition "A.Type == 'track' && (A.NetName == 'GND' || A.NetName == '+3V3')")
	(constraint track_width (min 0.2mm)))
(rule "Battery" (condition "A.Type == 'track' && A.hasNetclass('Power') && A.NetName != '/VBST'")
	(constraint track_width (min 0.5mm)))
(rule "Power clearance" (condition "A.hasNetclass('Power')") (constraint clearance (min 0.4mm)))
(rule "other" (condition "A.Type == 'track' && B.Type == 'pad'") (constraint clearance (min 0.3mm)))
(rule "no vias" (condition "A.NetName == 'SIG' || A.hasNetclass('Power')") (constraint via_count (max 0)))
(rule "short" (condition "A.NetName == 'SIG'") (constraint length (max 4mm)))
"""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="gridrouter-readers-")
        self.pro, self.dru = os.path.join(d, "p.kicad_pro"), os.path.join(d, "p.kicad_dru")
        with open(self.pro, "w") as f:
            json.dump(self.PRO, f)
        with open(self.dru, "w") as f:
            f.write(self.DRU)

    def test_class_table(self):
        proj, rules = kifiles.read_project(self.pro), kifiles.read_dru(self.dru)
        self.assertEqual([r["name"] for r in rules], ["floor", "clear", "Supply", "Battery", "Power clearance",
                                                      "other", "no vias", "short"])
        nets = ["GND", "+3V3", "SIG", "X", "/VIN", "/VBST"]
        self.assertEqual([kifiles.net_class(proj, n) for n in nets],
                         ["Default", "Default", "Default", "Power", "Power", "Power"])
        table, of, notes = kifiles.class_table(proj, rules, nets)
        self.assertEqual(of, {"GND": "Default + Supply", "+3V3": "Default + Supply", "SIG": "Default",
                              "X": "Power + Battery", "/VIN": "Power + Battery", "/VBST": "Power"})
        self.assertEqual((table["Default + Supply"]["track"], table["Default + Supply"]["min_width"]), (0.2, 0.2))
        self.assertEqual((table["Default"]["track"], table["Default"]["min_width"]), (0.127, 0.09))
        self.assertEqual((table["Power + Battery"]["track"], table["Power + Battery"]["min_width"]), (0.5, 0.5))
        self.assertEqual((table["Power"]["track"], table["Power"]["min_width"]), (0.5, 0.09))
        self.assertEqual(table["Power"]["clearance"], 0.4)
        self.assertEqual(table["Default"]["clearance"], 0.127)
        self.assertEqual(notes, ["rule file: not per-net, not seen by the router (DRC checks it): other"])
        cl = lambda n: kifiles.net_class(proj, n)
        self.assertEqual(kifiles.no_via_nets(rules, nets, cl), ["/VBST", "/VIN", "SIG", "X"])
        self.assertEqual(kifiles.max_lengths(rules, nets, cl), {"SIG": 4.0})

    def test_conditions(self):
        ev = kifiles.eval_condition
        self.assertTrue(ev("!(A.NetName == 'a') && A.Type == 'via'", "b", "C", "via"))
        self.assertFalse(ev("A.hasNetclass('C') && A.NetName != 'b'", "b", "C"))
        for bad in ("A.Net != B.Net", "A.intersectsArea('x')", "A.NetName == ", "(A.Type == 'track'"):
            with self.assertRaises(kifiles._Unknown, msg=bad):
                ev(bad, "n", "C")


# ---------------------------------------------------------------- KA-1 .. KA-6

@unittest.skipIf(NO_BOARDS, NO_BOARDS)
class KnownAnswers(unittest.TestCase):

    def test_ka1_zoned_board(self):
        """KA-1: BR-02-68 user board (no copper), BR-02-68/setup project files renamed; the
        input set up by ka1_edit (AE1 at its BR-02-69 position, the fixed copper of KA1_FIXED
        from the BR-02-69 run board).  Class mode, 0.05 mm cells (KA1_OPTS): 4 layers, In1 a
        links layer with the GND plane, In2 one with the +3V3 plane, outlines from the zones
        with the /+3V3_U1 island kept out; U2's escape planned and laid in reserve mode (no
        hand table); every GND / +3V3 cluster dropped to its inner plane.  Targets: at most 2
        unconnected, planes.py passes, 0 track_width violations, U2's per-pin report."""
        rep = run_board("BR-02-68-user", edit=ka1_edit, **KA1_OPTS)
        ed = rep["edit"]
        row = figures_row(rep)
        esc = rep["escape"]["U2"]
        row.update(escape=esc["report"]["counts"], crossings=esc["report"]["crossings"],
                   input_deviations=ed["deviations"], fixed_copper=ed["copied"],
                   plane_layers=[{k: v for k, v in p.items() if k != "keepout_from"}
                                 for p in rep["plane_layers"]],
                   plane_drops=rep["plane_drops"], plane_drops_failed=rep["plane_drops_failed"],
                   track_width=rep["drc"]["by_type"].get("track_width", 0),
                   planes_fail=rep["planes"]["fail"])
        FIGURES["KA-1"] = row
        print("\n" + esc["text"], flush=True)
        # the input: every fixed net copied, AE1 moved, nothing else moved by more than 1 nm
        self.assertEqual(sorted(ed["copied"]), sorted(KA1_FIXED))
        self.assertTrue(all(n > 0 for n in ed["copied"].values()), ed["copied"])
        self.assertEqual([m[0] for m in ed["moved"]], ["AE1"])
        self.assertAlmostEqual(ed["moved"][0][1], 0.187, places=3)
        # the per-pin report: every U2 pin, each escaped, skipped or refused with a reason
        pins = esc["report"]["pins"]
        self.assertEqual(len(pins), ed["u2_signal_pads"])
        for p in pins:
            self.assertIn(p["kind"], escape.ESCAPED + ("refused", "skipped"), p)
            if p["kind"] == "refused":
                self.assertTrue(any(p["reason"].startswith(x) for x in escape.REASONS), p)
        self.assertEqual(rep["layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual([(p["layer"], p["net"]) for p in rep["plane_layers"]],
                         [("In1.Cu", "GND"), ("In2.Cu", "+3V3")])
        self.assertIn("+3V3_U1 inductor to output capacitors (In2)", rep["plane_layers"][1]["keepout_from"])
        # the targets (not met is a failure, with the figures above and in the report)
        miss = []
        if rep["drc"]["unconnected"] > 2:
            miss.append("%d unconnected (target at most 2)" % rep["drc"]["unconnected"])
        if not rep["planes"]["passed"]:
            miss.append("planes.py failed: %s" % "; ".join(rep["planes"]["fail"]))
        if rep["drc"]["by_type"].get("track_width", 0):
            miss.append("%d track_width violations (target 0)" % rep["drc"]["by_type"]["track_width"])
        self.assertFalse(rep["planes_plant"]["passed"], "planes.py --plant passed: its checks are blind")
        if miss:
            self.fail("KA-1 target not met: %s; failed pads %s %s; see %s"
                      % ("; ".join(miss), len(rep["failed"]), rep["reasons"], rep["folder"]))

    def test_ka2_fine_pitch_escape(self):
        """KA-2: BR-02-62 run board, its copper stripped; class mode, 0.05 mm cells; U2's
        escape planned and committed as copper, nothing else routed (KA2_OPTS).  Every U2
        signal pin escaped or refused with an allowed reason; the escapes keep every clearance
        (this file's geometry, test_escape.copper_errors, against every pad near U2, and
        KiCad's DRC: no clearance-type violation); every refusal's audit re-measured
        (ka2_check: test_escape.confirm_audit, before the plan is laid); the number of refused
        pins reported."""
        rep = run_board("BR-02-62-run", check=ka2_check, **KA2_OPTS)
        esc = rep["escape"]["U2"]
        chk = esc["check"]
        counts = esc["report"]["counts"]
        refused = [p for p in esc["report"]["pins"] if p["kind"] == "refused"]
        bad_drc = {k: v for k, v in rep["drc"]["by_type"].items() if k in KA2_DRC}
        row = figures_row(rep)
        row.update(escape=counts, refused=len(refused), crossings=esc["report"]["crossings"],
                   refusals=[[p["pin"], p["net"], p["reason"]] for p in refused],
                   audit_causes=chk["causes"], unconfirmed=len(chk["unconfirmed"]),
                   copper_errors=len(chk["copper_errors"]), drc_clearance=bad_drc)
        FIGURES["KA-2"] = row
        print("\n" + esc["text"], flush=True)
        print("[KA-2] %d refused pins of %d planned; audit causes re-measured %s" % (
            len(refused), sum(v for k, v in counts.items() if k not in ("skipped", "existing")),
            chk["causes"]), flush=True)
        self.assertEqual(len(esc["report"]["pins"]), chk["u2_signal_pads"])
        for p in esc["report"]["pins"]:
            self.assertIn(p["kind"], escape.ESCAPED + ("refused", "skipped"), p)
            if p["kind"] == "refused":
                self.assertTrue(any(p["reason"].startswith(x) for x in escape.REASONS), p)
            if p["kind"] == "skipped":
                self.assertTrue(p["detail"] in ("no net", "no-connect"), p)
        self.assertEqual(chk["copper_errors"], [], "escape copper too close: %s" % chk["copper_errors"][:3])
        self.assertEqual(bad_drc, {}, "KiCad DRC: clearance violations at the escapes")
        self.assertEqual(chk["unconfirmed"], [], "refusal causes not confirmed: %s" % chk["unconfirmed"][:5])
        self.assertEqual(chk["refused_without_audit"], [])

    def classes_run(self, ka, copy_name):
        """A class-mode run: the KA-1 checks of a run, every laid width its class's (the
        router lays each class's net at that class's width or not at all; the plane nets'
        drops too), and 0 track_width violations in KiCad's DRC."""
        rep = run_board(copy_name, classes=1)
        row = figures_row(rep)
        row.update(vias_by_size=rep["vias_by_size"], via_sites=rep["via_sites"],
                   levels=rep["classes"]["levels"], class_widths_laid=rep["class_widths_laid"])
        FIGURES[ka] = row
        self.assertIn("passed", rep["planes"])
        self.assertFalse(rep["planes_plant"]["passed"], "planes.py --plant passed: its checks are blind")
        self.assertEqual(len(rep["failed"]), sum(rep["reasons"].values()))
        self.assertEqual(rep["fallbacks"], [], "a fallback was laid with no class allowing one")
        for k, laid in rep["class_widths_laid"].items():
            want = rep["class_table"][k]["track"]
            self.assertEqual([float(w) for w in laid], [round(want, 4)],
                             "class %s asks %.4g mm, laid %s" % (k, want, laid))
        self.assertEqual(rep["drc"]["by_type"].get("track_width", 0), 0, rep["drc"]["by_type"])
        for f in rep["failed"]:
            if f[2] == "no_path":
                self.assertIn("at class ", f[3])
        return rep

    def test_ka3_class_widths(self):
        """KA-3: the BR-02-62 run board (as KA-2) in class mode: 0 track_width violations."""
        self.classes_run("KA-3", "BR-02-62-run")

    def test_ka4_class_nets(self):
        """KA-4: BR-02-64 run board, its copper stripped, in class mode: every class net at its
        class width or in the failures, 0 track_width violations; the via sites around U2."""
        rep = self.classes_run("KA-4", "BR-02-64-run")
        vs = rep["via_sites"]
        if vs is not None:
            self.assertGreaterEqual(vs["own_plane"], vs["largest_plane"])

    def test_ka5a_reference_run(self):
        """KA-5 (a): the dongle generator as BR-02-62 ran it, patched only to set
        queue_remaining (and to log), run against this tree with GEN_PCB_RIPS lowered so that
        the budget is spent."""
        self.assertEqual(genpcb_ref.netlist_check(KA_DIR), [],
                         "the netlist no longer matches the board BR-02-62 wrote")
        work = tempfile.mkdtemp(prefix="ka5a-", dir=out_dir())
        genpcb_ref.prepare(KA_DIR, work, patch=True)
        res = genpcb_ref.run(work, os.path.dirname(HERE), rips=KA5_GENPCB_RIPS)
        rep = res["report"]
        self.assertIsNotNone(rep, "gen_pcb.py wrote no report (exit %d); see %s" % (res["rc"], res["log"]))
        self.assertEqual(rep["max_rips"], KA5_GENPCB_RIPS)
        n = check_budget_warning(self, rep["calls"], rep["warnings"], rep["max_rips"])
        reasons, caller = check_reasons(self, rep["failed"], rep["reasons"])
        fig = genpcb_ref.log_figures(res["log"])
        FIGURES["KA-5a"] = {"gen_pcb_rips": KA5_GENPCB_RIPS, "rips": rep["rips"], "failed": len(rep["failed"]),
                            "reasons": reasons, "caller_entries": len(caller),
                            "warnings": rep["warnings"], "log": fig, "seconds": res["seconds"], "folder": work}
        print("\n[KA-5a, %.0f s] rips %d of %d, %d failed %s, caller entries %d, warnings %s; log %s"
              % (res["seconds"], rep["rips"], rep["max_rips"], len(rep["failed"]), reasons, len(caller),
                 rep["warnings"], fig), flush=True)
        if n == 0:
            self.fail("not reproduced: rips reached %d of %d; the budget warning was never due"
                      % (rep["rips"], rep["max_rips"]))

    def test_ka5b_driver_budget(self):
        """KA-5 (b): this driver on the BR-02-62 run board with max_rips = 20."""
        rep = run_board("BR-02-62-run", max_rips=KA5_DRIVER_RIPS)
        FIGURES["KA-5b"] = figures_row(rep)
        n = check_budget_warning(self, rep["calls"], rep["warnings"], KA5_DRIVER_RIPS, queue_index=4)
        failed = [(f[0], f[1]) for f in rep["failed"]]
        reasons = [(f[2], f[3]) for f in rep["failed"]]
        _, caller = check_reasons(self, failed, reasons)
        self.assertEqual(caller, [])
        if n == 0:
            self.fail("not reproduced: rips reached %d of %d" % (rep["router"]["rips"], KA5_DRIVER_RIPS))

    def test_ka6_fixed_copper(self):
        """KA-6: BR-02-70 user board with its copper kept (fixed), BR-02-70/run project files;
        a chain's end segments deleted (ka6_cut), its middle piece joined again.  Class mode
        (exact clearances) with 0.05 mm cells: the user's escape of the chosen net from U2.20
        (0.4 mm pitch) lies at y = 92.55 mm, between two 0.1 mm cell rows; at 0.1 mm (legacy or
        class mode) U2.20 has no way out of its pad (no_path)."""
        rep = run_board("BR-02-70-user", edit=ka6_cut, classes=1, cell=0.05)
        ed = rep["edit"]
        row = figures_row(rep)
        row.update(net=ed["net"], chain=ed["chain"], deleted=ed["deleted"], middle=ed["middle"],
                   fixed=rep["fixed"])
        FIGURES["KA-6"] = row
        self.assertEqual(ed["island_pads"], [], "the middle piece still reaches a pad")
        self.assertEqual(len(rep["failed"]), sum(rep["reasons"].values()))
        self.assertEqual(rep["fixed"]["pieces"], len(ed["before"]) - 2)
        self.assertIn(ed["net"], [c[0] for c in rep["calls"]], "the cut net was not routed")
        board = pcbnew.LoadBoard(os.path.join(rep["folder"], rep["board"]))
        after = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
        changed = [u for u, v in sorted(ed["before"].items())
                   if u not in ed["deleted_uuids"] and (u not in after or _item(after[u]) != v)]
        self.assertEqual(changed, [], "kept items changed or gone")
        for u in ed["deleted_uuids"]:
            self.assertNotIn(u, after)
        pads = _reached_pads(board, [after[u] for u in ed["middle"]])
        row["middle_reaches"] = pads
        self.assertTrue(pads, "the middle piece is still an island after routing")
        self.assertEqual(rep["drc"]["unconnected"], 0, rep["drc"])


# ---------------------------------------------------------------- KA-1 board edit, KA-2 check

_ADDED = []             # items added to a board copy, and the source boards, kept referenced


def _signal_pads(fp):
    """The pads of fp whose number does not repeat (an exposed pad's pieces and holes share
    theirs): the pins the escape report must list."""
    nums = collections.Counter(p.GetNumber() for p in fp.Pads())
    return sum(1 for p in fp.Pads() if nums[p.GetNumber()] == 1 and
               not p.HitTest(fp.GetPosition()))


def ka1_edit(board):
    """KA-1's input (the owner's decisions): AE1 moved to its position on the BR-02-69 run
    board, and the tracks of the KA1_FIXED nets copied from that board (they become fixed
    copper).  Every other footprint is compared with the BR-02-69 board: moved (more than
    10 nm) ones are listed, not moved.  The source board is copied to a temporary folder and
    loaded from there: KiCad's file lock would otherwise touch the read-only KA folder."""
    tmp = tempfile.mkdtemp(prefix="ka1_src_")
    src_path = os.path.join(tmp, os.path.basename(KA1_SOURCE))
    shutil.copy(os.path.join(KA_DIR, KA1_SOURCE), src_path)
    src = pcbnew.LoadBoard(src_path)
    _ADDED.append(src)
    fs = {f.GetReference(): f for f in src.GetFootprints()}
    moved, nm = [], []
    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        ref = fp.GetReference()
        s = fs.get(ref)
        if s is None:
            continue
        a, b = s.GetPosition(), fp.GetPosition()
        dx, dy = pcbnew.ToMM(a.x - b.x), pcbnew.ToMM(a.y - b.y)
        if abs(dx) > 1e-5 or abs(dy) > 1e-5 or s.GetOrientationDegrees() != fp.GetOrientationDegrees() \
                or s.GetLayer() != fp.GetLayer():
            moved.append([ref, round(dx, 6), round(dy, 6), s.GetOrientationDegrees() - fp.GetOrientationDegrees()])
        elif dx or dy:
            nm.append(ref)
    for ref, dx, dy, _ in moved:
        if ref == "AE1":
            fp = [f for f in board.GetFootprints() if f.GetReference() == ref][0]
            fp.SetPosition(fs[ref].GetPosition())
    copied, skipped = collections.Counter(), collections.Counter()
    for t in src.GetTracks():
        name = t.GetNetname()
        if name not in KA1_FIXED:
            continue
        if t.Type() != pcbnew.PCB_TRACE_T:
            skipped[name] += 1
            continue
        n = pcbnew.PCB_TRACK(board)
        n.SetStart(t.GetStart())
        n.SetEnd(t.GetEnd())
        n.SetWidth(t.GetWidth())
        n.SetLayer(board.GetLayerID(src.GetLayerName(t.GetLayer())))
        n.SetNet(board.FindNet(name))
        board.Add(n)
        _ADDED.append(n)
        copied[name] += 1
    u2 = [f for f in board.GetFootprints() if f.GetReference() == "U2"][0]
    dev = ["AE1 moved by (%+.3f, %+.3f) mm to its BR-02-69 position" % tuple(m[1:3])
           for m in moved if m[0] == "AE1"]
    dev.append("fixed copper: %d tracks of %s copied from the BR-02-69 run board"
               % (sum(copied.values()), ", ".join(KA1_FIXED)))
    if nm:
        dev.append("%s differ from the BR-02-69 board by 10 nm or less (not moved)" % ", ".join(nm))
    return {"moved": moved, "nm_only": nm, "copied": dict(copied), "not_tracks": dict(skipped),
            "deviations": dev, "u2_signal_pads": _signal_pads(u2)}


def ka2_check(d, plan, part, pads):
    """KA-2's independent checks of U2's plan, before it is laid: every refused pin's audit
    re-measured (test_escape.confirm_audit: this file's own geometry on the pads' boxes, the
    grid values read back), and the planned copper against every pad near U2 and against
    itself (test_escape.copper_errors)."""
    import test_escape as te
    causes, unconfirmed, no_audit = collections.Counter(), [], []
    for p in plan.pins.values():
        if p.kind != "refused":
            continue
        if not p.audit:
            no_audit.append(p.pin)
        seen, bad = te.confirm_audit(d.r, plan, pads, p)
        causes.update(seen)
        unconfirmed += [[p.pin, str(c), str(cause), k] for c, cause, k in bad]
    S, V = te.planned_copper(d.r, plan)
    errs = te.copper_errors(d.r, pads, S, V)
    u2 = [f for f in d.board.GetFootprints() if f.GetReference() == part.ref][0]
    return {"causes": dict(sorted(causes.items())), "unconfirmed": unconfirmed,
            "refused_without_audit": no_audit, "copper_errors": [list(map(str, e)) for e in errs],
            "u2_signal_pads": _signal_pads(u2), "planned_tracks": len(S), "planned_vias": len(V)}


# ---------------------------------------------------------------- KA-6 board edit

def _item(t):
    """What KA-6 compares of a track or via: type, net, layer, start, end, width (vias: the
    position twice, the F.Cu diameter and the drill), in board units."""
    if t.Type() == pcbnew.PCB_VIA_T:
        p = t.GetPosition()
        return ["via", t.GetNetname(), None, [p.x, p.y], [p.x, p.y], t.GetWidth(pcbnew.F_Cu),
                t.GetDrillValue()]
    a, b = t.GetStart(), t.GetEnd()
    return [type(t).__name__, t.GetNetname(), t.GetLayer(), [a.x, a.y], [b.x, b.y], t.GetWidth(), None]


def _reached_pads(board, items):
    """The pads (ref.number) KiCad's connectivity reaches from items through copper."""
    board.BuildConnectivity()
    conn = board.GetConnectivity()
    seen = set(t.m_Uuid.AsString() for t in items)
    todo, pads = list(items), set()
    while todo:
        for o in conn.GetConnectedItems(todo.pop()):
            u = o.m_Uuid.AsString()
            if type(o).__name__ == "PAD":
                pads.add("%s.%s" % (o.GetParentFootprint().GetReference(), o.GetNumber()))
            elif u not in seen and type(o).__name__ in ("PCB_TRACK", "PCB_VIA", "PCB_ARC"):
                seen.add(u)
                todo.append(o)
    return sorted(pads)


def _chain(segs):
    """segs in path order if they form one simple open path of straight segments (every end
    point shared by at most two of them), else None."""
    ends = collections.defaultdict(list)
    for t in segs:
        for p in (t.GetStart(), t.GetEnd()):
            ends[(p.x, p.y)].append(t)
    if any(len(v) > 2 for v in ends.values()):
        return None
    tips = sorted(k for k, v in ends.items() if len(v) == 1)
    if len(tips) != 2:
        return None
    out, at = [], tips[0]
    while True:
        nxt = [t for t in ends[at] if not out or t is not out[-1]]
        if not nxt:
            break
        t = nxt[0]
        out.append(t)
        a, b = (t.GetStart().x, t.GetStart().y), (t.GetEnd().x, t.GetEnd().y)
        at = b if a == at else a
    return out if len(out) == len(segs) else None


# Tracks removed from a board stay referenced here: in KiCad 10's Python, freeing the proxy of
# a removed PCB_TRACK ("no destructor found") breaks SWIG's types for the rest of the process
# (BOX2I and VECTOR2I come back as bare SwigPyObjects).
_REMOVED = []


def _touches_pad(t, pads):
    """Track t's copper (sampled every 0.05 mm along it, its half width around each point)
    meets a pad on its layer."""
    a, b = t.GetStart(), t.GetEnd()
    n = max(1, int(math.ceil(math.hypot(b.x - a.x, b.y - a.y) / 50000.0)))
    on = [p for p in pads if p.IsOnLayer(t.GetLayer())]
    for k in range(n + 1):
        q = pcbnew.VECTOR2I(int(round(a.x + (b.x - a.x) * k / n)), int(round(a.y + (b.y - a.y) * k / n)))
        if any(p.HitTest(q, t.GetWidth() // 2) for p in on):
            return True
    return False


def ka6_cut(board):
    """KA-6's change to the board copy: the first net by name (not a zone's net) whose copper
    is one chain of 3 or more straight segments (no vias), no middle segment touching a pad
    (_touches_pad), loses its two end segments.  Returns the net, the deleted and middle
    items, every item before the change (_item, by UUID), the nets passed over (a middle
    segment on a pad) and the pads KiCad's connectivity still reaches from the middle piece
    (KA-6 asserts none: an island).  The removed items are kept in _REMOVED."""
    tracks = list(board.GetTracks())
    before = {t.m_Uuid.AsString(): _item(t) for t in tracks}
    zone_nets = set(z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea())
    pads = [p for fp in board.GetFootprints() for p in fp.Pads()]
    by_net = collections.defaultdict(list)
    for t in tracks:
        by_net[t.GetNetname()].append(t)
    passed = []
    for net in sorted(n for n in by_net if n and n not in zone_nets):
        items = by_net[net]
        if any(t.Type() != pcbnew.PCB_TRACE_T for t in items) or len(items) < 3:
            continue
        chain = _chain(items)
        if chain is None:
            continue
        if any(_touches_pad(t, pads) for t in chain[1:-1]):
            passed.append(net)
            continue
        cut, middle = [chain[0], chain[-1]], chain[1:-1]
        deleted = [_item(t) for t in cut]
        deleted_uuids = [t.m_Uuid.AsString() for t in cut]
        for t in cut:
            board.Remove(t)
        _REMOVED.extend(cut)
        return {"net": net, "chain": len(chain), "deleted": deleted, "deleted_uuids": deleted_uuids,
                "middle": [t.m_Uuid.AsString() for t in middle], "before": before,
                "passed_over": passed, "island_pads": _reached_pads(board, middle)}
    raise AssertionError("KA-6: no net whose copper is one chain of 3 or more segments")


# ---------------------------------------------------------------- KA-7

# The nested stack-up of the dongle generator, copied from commits/01-ddb0b47/scripts/gen_pcb.py
# (line 553, JLC04101H-3313A).  dump_board raised TypeError on it before flatten_stackup (M0).
STACKUP = [("F.Cu", 0.035), ("prepreg", [("3313 RC57%", 0.107, 4.1), ("1080 RC67%", 0.0764, 3.91)]),
           ("In1.Cu", 0.0152), ("core", [("Core 0.5mm H/HOZ", 0.5, 4.6)]), ("In2.Cu", 0.0152),
           ("prepreg", [("1080 RC67%", 0.0764, 3.91), ("3313 RC57%", 0.107, 4.1)]), ("B.Cu", 0.035)]
FLAT = [("F.Cu", 0.035, None), ("prepreg 3313 RC57%", 0.107, 4.1), ("prepreg 1080 RC67%", 0.0764, 3.91),
        ("In1.Cu", 0.0152, None), ("core Core 0.5mm H/HOZ", 0.5, 4.6), ("In2.Cu", 0.0152, None),
        ("prepreg 1080 RC67%", 0.0764, 3.91), ("prepreg 3313 RC57%", 0.107, 4.1), ("B.Cu", 0.035, None)]
MALFORMED = [
    STACKUP[:1] + [("prepreg", [("3313 RC57%", "0.107", 4.1)])],        # thickness as text
    STACKUP[:1] + [("prepreg", [])],                                    # no sub-layers
    STACKUP[:1] + [("prepreg", [("3313 RC57%", 0.107, 4.1, 0.02)])],    # sub-layer too long
    STACKUP[:1] + [("prepreg", [("3313 RC57%", 0.107, 4.1)], 4.1)],     # er on the dielectric
    STACKUP[:1] + [("core", [("Core 0.5mm H/HOZ", None, 4.6)])],
    STACKUP[:1] + [("core", [(0.5, 4.6)])],                             # sub-layer with no name
    STACKUP[:1] + [("core", "0.5")],
    [("F.Cu",)],
    "F.Cu 0.035",
]


@unittest.skipIf(pcbnew is None, "needs KiCad's Python (pcbnew); run make test-boards")
class KA7Stackup(unittest.TestCase):

    def test_ka7_nested_stackup(self):
        from gridrouter import tracefile as tf
        from gridrouter.kicad_trace import dump_board
        from gridrouter.recorder import Recorder, TracedRouter
        from test_kicad_trace import make_board
        board = make_board()
        path = os.path.join(tempfile.mkdtemp(prefix="ka7-"), "ka7.grtrace")
        r = TracedRouter(40, 30, 0.1)
        nx = r.NX
        with Recorder(path) as rec:
            rec.attach(r, origin=(100.0, 80.0), nets={1: "SIG"})
            r.add_pad(1, (0,), 1.0, 1.0, 0.9, 0.9, 1.1, 1.1, 0)
            r.add_pad(1, (0,), 3.0, 2.0, 2.9, 1.9, 3.1, 2.1, 0)
            r.snapshot()
            r.route_net(1, "SIG", [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "R1.1"),
                                   (3.0, 2.0, (0,), [(0, 20 * nx + 30)], "R1.2")], False, 0)
            rec.routes()
            st = dump_board(rec, board, pcbnew, "placed", origin=(100.0, 80.0), stackup=STACKUP)
            self.assertGreater(st["bytes"], 0)
            for bad in MALFORMED:
                try:
                    dump_board(rec, board, pcbnew, "malformed", origin=(100.0, 80.0), stackup=bad)
                except ValueError as e:
                    self.assertIn("stackup", str(e), "not a plain message: %s" % e)
                except TypeError as e:          # the old failure (KA-7)
                    self.fail("TypeError on %r: %s" % (bad, e))
                else:
                    self.fail("malformed stack-up written: %r" % (bad,))
        tr = tf.read_trace(path)
        self.assertEqual(tr.errors, [])
        self.assertEqual([e for e in tf.check(tr) if not e.startswith("warning: ")], [])
        brds = [c.data for c in tr.chunks if c.tag == "BRD "]
        self.assertEqual([b.label for b in brds], ["placed"], "a refused stack-up wrote a board")
        got = brds[0].stackup
        self.assertEqual([s[2] for s in got], [f[0] for f in FLAT])
        for (th, er, name), (fname, fth, fer) in zip(got, FLAT):
            self.assertAlmostEqual(th, fth, places=9, msg=name)
            if fer is None:
                self.assertTrue(math.isnan(er), name)
            else:
                self.assertAlmostEqual(er, fer, places=9, msg=name)
        FIGURES["KA-7"] = {"stackup_items": len(got), "names": [s[2] for s in got], "malformed_refused": len(MALFORMED)}


if __name__ == "__main__":
    _res = unittest.main(verbosity=2, exit=False).result
    # pcbnew's SWIG objects can crash KiCad's Python in its final garbage collection
    # (SIGSEGV in Py_FinalizeEx after the work is done): flush and leave without it
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if _res.wasSuccessful() else 1)
