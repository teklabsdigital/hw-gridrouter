# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""KA-5 (a): the reference run.  A copy of the dongle generator as BR-02-62 ran it
(hwtmp/BR-02-62/head/scripts/gen_pcb.py, which reads GRIDROUTER_PATH and GEN_PCB_RIPS),
run on a copy of its netlist in a temporary folder, against a given router tree.

The netlist: commits/01-ddb0b47/hardware/obd2_dongle.net (dated 2026-11-27, all nets in
the Default class).  Its footprints and pad nets equal those of the board BR-02-62 wrote
(hwtmp/BR-02-62/head/out); netlist_check() checks that, and a run of the unpatched copy
against the main branch gives the same copper as head/out (see the command line below).

Patched copy (patch=True), four insertions, each at a line that must occur exactly once:
  1. after `r.skip_joined_stubs = True` in route_all: ka5_hook.install(r) wraps r.route_net
     to log (name, rips before, rips after, rip_budget warnings given) per call;
  2. after the main queue is built: r.queue_remaining = lambda: len(queue);
  3. the same in settle(), whose queue is its own, after `queue = list(again)`;
  4. before route_all's `return r`: ka5_hook.dump(r) writes the router's report as JSON
     (KA5_REPORT): failed, failure_reasons(), warnings, MAX_RIPS, rips, the call log.
Nothing else changes: the copy routes exactly as the original (the hook only observes).

Command line (KiCad's Python not needed to start it; the run itself uses it):

    python3 tests/boards/genpcb_ref.py KA_DIR TREE WORK [--rips N] [--no-patch]

prints the run's figures and, with --no-patch, compares the board with BR-02-62/head/out.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from boards import kifiles  # noqa: E402

SCRIPTS = os.path.join("hwtmp", "BR-02-62", "head", "scripts")
NETLIST = os.path.join("commits", "01-ddb0b47", "hardware", "obd2_dongle.net")
HEAD_OUT = os.path.join("hwtmp", "BR-02-62", "head", "out", "obd2_dongle.kicad_pcb")
HEAD_LOG = os.path.join("hwtmp", "BR-02-62", "head.log")

HOOK = '''"""KA-5 hook, imported by the patched gen_pcb.py copy (tests/boards/genpcb_ref.py)."""
import json
import os

CALLS = []


def install(r):
    orig = r.route_net

    def route_net(net, name, pads, wide, power):
        before, nw = r.rips, len(getattr(r, "warnings", ()))
        out = orig(net, name, pads, wide, power)
        CALLS.append([str(name), before, r.rips,
                      sum(1 for w in getattr(r, "warnings", [])[nw:] if w[0] == "rip_budget")])
        return out
    r.route_net = route_net


def dump(r):
    path = os.environ.get("KA5_REPORT")
    if not path:
        return
    reasons = r.failure_reasons() if hasattr(r, "failure_reasons") else []
    data = {"max_rips": r.MAX_RIPS, "rips": r.rips,
            "failed": [[str(x) for x in f[:2]] + ([len(f[2])] if len(f) > 2 else []) for f in r.failed],
            "failed_raw": [repr(f) for f in r.failed],
            "reasons": [list(x) for x in reasons],
            "warnings": [[k, p] for k, p in getattr(r, "warnings", [])],
            "fallbacks": [list(f) for f in getattr(r, "fallbacks", [])],
            "calls": CALLS}
    with open(path, "w") as f:
        json.dump(data, f, indent=1, default=str)
'''

PATCHES = [
    ("    r.skip_joined_stubs = True\n",
     "    r.skip_joined_stubs = True\n    import ka5_hook; ka5_hook.install(r)  # KA-5 patch\n"),
    ("    queue += sorted((n for n in todo if block(n) is None), key=order)      # 2. across the board\n",
     "    queue += sorted((n for n in todo if block(n) is None), key=order)      # 2. across the board\n"
     "    r.queue_remaining = lambda: len(queue)  # KA-5 patch\n"),
    ("            queue = list(again)\n",
     "            queue = list(again)\n            r.queue_remaining = lambda: len(queue)  # KA-5 patch\n"),
    ("        print(\"  ties:\", {k: v for k, v in feud.items() if k[0] in {f[0] for f in r.failed} and v >= 2})\n"
     "    return r\n",
     "        print(\"  ties:\", {k: v for k, v in feud.items() if k[0] in {f[0] for f in r.failed} and v >= 2})\n"
     "    import ka5_hook; ka5_hook.dump(r)  # KA-5 patch\n    return r\n"),
]


def kicad_python():
    """KiCad's Python: this one if it has pcbnew, else KICAD_PYTHON, else the macOS default."""
    try:
        import pcbnew  # noqa: F401
        return sys.executable
    except ImportError:
        pass
    return os.environ.get("KICAD_PYTHON") or \
        "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3"


def netlist_check(ka_dir):
    """Differences between the netlist and the board BR-02-62 wrote (empty when it matches)."""
    return kifiles.netlist_matches(os.path.join(ka_dir, HEAD_OUT), os.path.join(ka_dir, NETLIST))


def prepare(ka_dir, work, patch=True):
    """Copy the generator's scripts and the netlist into work/; patch the copy."""
    src = os.path.join(ka_dir, SCRIPTS)
    dst = os.path.join(work, "scripts")
    os.makedirs(dst)
    os.makedirs(os.path.join(work, "hardware"))
    for name in sorted(os.listdir(src)):
        if name.endswith((".py", ".json")):
            shutil.copy(os.path.join(src, name), os.path.join(dst, name))
    shutil.copy(os.path.join(ka_dir, NETLIST), os.path.join(work, "hardware", "obd2_dongle.net"))
    if patch:
        path = os.path.join(dst, "gen_pcb.py")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        for old, new in PATCHES:
            n = text.count(old)
            if n != 1:
                raise RuntimeError("gen_pcb.py patch: anchor found %d times: %r" % (n, old[:60]))
            text = text.replace(old, new)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        with open(os.path.join(dst, "ka5_hook.py"), "w") as f:
            f.write(HOOK)
    return work


def run(work, tree, rips=None, timeout=1800):
    """Run the copy against the router tree with a private GRIDROUTER_LIB (built fresh in
    work/lib: build() compares file times only, so another tree's library must never be
    found).  Returns {"rc", "seconds", "log", "report" (dict or None), "board"}."""
    lib = os.path.join(work, "lib")
    os.makedirs(lib, exist_ok=True)
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    env = dict(os.environ, GRIDROUTER_PATH=os.path.abspath(tree),
               GRIDROUTER_LIB=os.path.join(lib, "libgridrouter" + ext),
               PYTHONDONTWRITEBYTECODE="1", KA5_REPORT=os.path.join(work, "ka5_report.json"))
    for k in [k for k in env if k.startswith("GEN_PCB_")] + ["GRIDROUTER_CFLAGS"]:
        env.pop(k, None)
    if rips is not None:
        env["GEN_PCB_RIPS"] = str(int(rips))
    log = os.path.join(work, "gen_pcb.log")
    hw = os.path.join(work, "hardware")
    t0 = time.time()
    with open(log, "w") as f:
        p = subprocess.run([kicad_python(), os.path.join(work, "scripts", "gen_pcb.py"),
                            "obd2_dongle.net", "obd2_dongle.kicad_pcb"],
                           cwd=hw, env=env, stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    out = {"rc": p.returncode, "seconds": round(time.time() - t0, 1), "log": log,
           "board": os.path.join(hw, "obd2_dongle.kicad_pcb"), "report": None}
    rep = env["KA5_REPORT"]
    if os.path.exists(rep):
        with open(rep) as f:
            out["report"] = json.load(f)
    return out


def log_figures(path):
    """The figures gen_pcb.py prints: routed segments / vias / rip-ups / seconds, the failed
    count, the DRC line."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    out = {}
    m = re.search(r"routed: (\d+) segments, (\d+) vias, (\d+) rip-ups, (\d+) s", text)
    if m:
        out.update(segments=int(m.group(1)), vias=int(m.group(2)), rips=int(m.group(3)), seconds=int(m.group(4)))
    m = re.search(r"^FAILED: (.*)$", text, re.M)
    out["failed"] = m.group(1).count("('") if m else 0
    m = re.search(r"^DRC: (\d+) unconnected, (\d+) violations (\{.*?\})", text, re.M)
    if m:
        out.update(unconnected=int(m.group(1)), violations=int(m.group(2)), by_type=m.group(3))
    m = re.search(r"^tracks: (\d+) mm, (\d+) vias", text, re.M)
    if m:
        out.update(track_mm=int(m.group(1)), board_vias=int(m.group(2)))
    return out


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    rips = None
    if "--rips" in argv:
        rips = argv[argv.index("--rips") + 1]
        args.remove(rips)
    if len(args) != 3:
        raise SystemExit(__doc__)
    ka_dir, tree, work = args
    patch = "--no-patch" not in argv
    print("netlist check:", netlist_check(ka_dir) or "matches head/out")
    if os.path.exists(work):
        raise SystemExit("%s exists; give a new folder" % work)
    prepare(ka_dir, work, patch)
    res = run(work, tree, rips)
    print("exit %d, %.0f s, log %s" % (res["rc"], res["seconds"], res["log"]))
    print("this run:", log_figures(res["log"]))
    print("head.log:", log_figures(os.path.join(ka_dir, HEAD_LOG)))
    if os.path.exists(res["board"]):
        d = kifiles.copper_diff(kifiles.board_copper(os.path.join(ka_dir, HEAD_OUT)),
                                kifiles.board_copper(res["board"]))
        print("copper against head/out:", "identical" if not d else "\n" + "\n".join(d))
    if res["report"]:
        rep = res["report"]
        print("report: rips %d of %d, %d failed, %d warnings" % (rep["rips"], rep["max_rips"], len(rep["failed"]),
                                                                 len(rep["warnings"])))
    return 0


if __name__ == "__main__":
    _rc = main(sys.argv[1:])
    # pcbnew's SWIG objects can crash KiCad's Python in its final garbage collection
    # (SIGSEGV in Py_FinalizeEx after the work is done): flush and leave without it
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc if isinstance(_rc, int) else 1)
