# gridrouter

A grid (maze) router for printed circuit boards, written for Python scripts that
generate KiCad boards. It routes 2 to 8 copper layers, with net classes, planes,
fixed copper, locked nets and reservations, and has an optional escape planner
for fine-pitch parts. The A* search, the occupancy grids and rip-up are in C;
the API is plain Python. Visual Gridrouter, the macOS app in
[`viewer/`](viewer/), replays a recorded routing run search by search, or
follows one live while the router writes it.

[![Visual Gridrouter replaying the routing of the OBD-II dongle's board](docs/assets/visual-gridrouter.gif)](docs/assets/kicadautorouter.mp4)

*Visual Gridrouter replaying the routing of the Bluetooth OBD-II dongle's
board, sped up from 1× to 64×. Click the picture for the original screen
recording (MP4, 28 s, 11.5 MB). A [shorter clip](docs/assets/kicadautorouter-small.mp4)
of the refine phase at 16× is also in the repository (MP4, 11 s, 3.4 MB).*

## Contents

- [What you are looking at](#what-you-are-looking-at)
- [Visual Gridrouter](#visual-gridrouter)
  ([what it does](#what-it-does), [build and run](#build-and-run),
  [record a trace](#record-a-trace))
- [The router](#the-router) ([quick start](#quick-start))
- [Documentation](#documentation)
- Reference: [Layout](#layout), [Build and test](#build-and-test) and its
  [Tests](#tests),
  [Model](#model) ([layers](#layers), [net classes](#net-classes-and-levels),
  [per-net settings](#per-net-settings), [locked nets](#locked-nets),
  [fixed copper](#fixed-copper), [reservations](#reservations-and-block_vias),
  [escape planner](#escape-planner), [reports and warnings](#reports-and-warnings)),
  [API reference](#api-reference), [Tracing](#tracing),
  [How it works](#how-it-works-and-how-it-differs-from-the-reference)
  and its [Deviations](#deviations),
  [Test and benchmark results](#test-and-benchmark-results),
  [How the OBD-II dongle uses it](#how-the-obd-ii-dongle-uses-it),
  [Platforms](#platforms), [What is untested](#what-is-untested),
  [Where this came from](#where-this-came-from), [Licence](#licence)

## What you are looking at

The animation is one recorded run of the board generator of the
[Bluetooth OBD-II dongle](https://github.com/teklabsdigital/hw-obd2-dongle),
which routes its board with this library. The generator wrote a trace file
(`.grtrace`) while it ran; the app plays that file back.

- **The board** is the dongle's KiCad board after placement, written into the
  trace by `gridrouter.kicad_trace.dump_board` and drawn in KiCad's default
  colours and layer order. The panel on the right lists its layers and object
  classes.
- **Searches.** Each A* search shows as a faint tint in its layer's colour,
  spreading over the cells in the order the search expanded them (the
  wavefront). When it settles, the path it found is drawn over it.
- **Tracks committing.** Each path becomes copper: red tracks on F.Cu, blue
  tracks on B.Cu, and vias where a path changes layer.
- **Rip-up and retry.** When a net cannot get through, the router searches
  again through other nets' tracks, rips up the nets in the way and routes
  them again later. Ripped-up copper fades out; a pad that could not be
  reached gets a red marker.
- **The caption** above the timeline names the phase, the net being routed
  and what the current event does, with running counts. The phases in the
  timeline ("plane stubs", "main queue", "polish", "refine", "group moves")
  are the dongle generator's own.
- **The timeline** has one bar per search (taller when it expanded more
  states, red when it found nothing), rip-up ticks in orange, and the
  playhead.
- **The end.** The generator writes the board again after its last zone fill
  and DRC. The app then shows that "final" board, with its copper zones and
  reference designators. The caption reports 1023 route_net calls and 0
  failed pads.

## Visual Gridrouter

![A search in progress: the wavefront of net /PAIR_BTN at the lower left of the board](docs/assets/visual-gridrouter-wavefront.png)

*A large search in progress, at 8×: the shaded area at the lower left is the
wavefront of search 352, for net /PAIR_BTN (379,968 states expanded), with the
path it found. Left: the nets table. Right: board, layers and object classes.
Below: caption, timeline and transport bar.*

![The refine phase: two failed pads and recently ripped-up copper](docs/assets/visual-gridrouter-ripup.png)

*Later, in the refine phase at 32×: route_net for /TX_INH has just ended with
two failed pads (R37.2 and U2.12), each marked with a red ring. White rings
mark the pads of that route_net, and the pale tracks are copper removed by a
recent rip-up, fading out.*

![The end of the run: the final board with its zone fills](docs/assets/visual-gridrouter-final.png)

*The end of the run (event 8006 of 8006): the final board as KiCad wrote it,
with zone fills on F.Cu and In1.Cu.*

Visual Gridrouter only watches: it reads trace files and never steers the
router. It does not open a `.kicad_pcb` file or route a board by itself; the
board it draws is the one the recorder wrote into the trace.

### What it does

The full list, with every key and menu, is in
[viewer/README.md](viewer/README.md) ("The app").

- **Opening.** File > Open, Open Recent, a double-click in Finder, a drop on
  the Dock icon or a window, or a path on the command line. Each trace is a
  read-only document.
- **Board.** The KiCad board stored in the trace, in KiCad 10's default
  colours and draw order. The Appearance panel shows or hides each layer and
  each object class (zones, tracks, pads, vias, holes, text, routed copper,
  wavefront and others), and picks which board to draw: by default the latest
  one at the playhead.
- **Playback and timeline.** Play, pause, play backward, step by event,
  search, commit, net, rip-up, failure or phase, and speed from 0.25× to 64×.
  Click or drag on the timeline to scrub.
- **Pacing.** Fit length (the whole run lasts 3 minutes at 1×), Nets only
  (copper commit by commit, no wavefronts), One net, Skip failed (searches
  that found nothing take no time) and Real time (the router's own timing,
  slowed down).
- **Wavefronts, ghosts and failures.** Each search's expanded cells in order,
  then its path, or its targets in red if it found none. Copper removed by a
  rip-up fades out over a moment. Failed pads keep a red marker until the
  net is tried again.
- **Nets table and highlight.** One row per net with its route_net calls,
  searches, commits, vias, rip-ups, failed pads, states expanded, router time
  and state at the playhead (routing, failed, ripped, complete, routed, not
  started). Filter and sort it. Selecting a net, in the table or by clicking
  it on the board, highlights it the way KiCad's net highlight does.
- **Per-net history.** For the selected net: each route_net call with its
  searches, commits and result, and each rip-up of its copper with what
  caused it. Double-click a line to go to that event. The net's events are
  also marked on the timeline.
- **Following a run live.** Open a trace while the router is still writing
  it, or before the file exists ("Waiting for the file"). The window follows
  the run as it grows and shows a live indicator; scrub back to look at
  something, then press Live to catch up. When the recorder finishes, the
  indicator says "Complete".
- **Status line.** The cursor position in board millimetres, the zoom and
  what is under the pointer (a pad and its net, router copper and the event
  that committed it, a wavefront cell and its cost).
- **Command-line tools.** `rvrender` draws any position of a trace to a PNG
  without a window; `rvdump` prints a trace's contents and can follow a file
  that is being written.

Platform: macOS 14 or later on Apple Silicon. That is the only client built
today. Windows and Linux clients are planned on the same portable C++ core;
they have not been built.

### Build and run

It needs only Apple's Command Line Tools (Swift 6 and clang); Xcode is not
required. From the repository root:

```sh
make -C viewer app      # builds viewer/build/Visual Gridrouter.app (swift build -c release)
make -C viewer run      # opens the app built by `make app`
make -C viewer test     # core tests, C99 header check and golden images
```

To open a trace from a terminal, or to wait for one that a run is about to
write:

```sh
"viewer/build/Visual Gridrouter.app/Contents/MacOS/RouteViewer" run.grtrace
```

A small sample trace is in the repository:
`viewer/core/tests/data/small.grtrace` (an 80 x 50 board with a rip-up, a
failed plane drop and a repeated search).

### Record a trace

Without KiCad, from the repository root:

```sh
python3 examples/record_bench.py run.grtrace --size small   # an 80 x 50 board, about 200 KB
python3 examples/record_bench.py run.grtrace                # the tests/bench.py board, 21.8 MB
```

Then open `run.grtrace` in the app. To watch the run live instead, start the
app on the path first (the command above); it waits for the file and follows
it as it is written.

In your own script, use `TracedRouter` in place of `gridrouter.Router` and
attach a `Recorder`:

```python
from gridrouter.recorder import Recorder, TracedRouter

r = TracedRouter(nx, ny, 0.1)             # the same arguments and results as gridrouter.Router
with Recorder("run.grtrace") as rec:
    rec.attach(r, nets={1: "A"})          # router net numbers to names
    rec.phase("routing")
    ...                                   # add_pad, snapshot, route_net as usual
```

The app reads trace format 1. A trace of a router that uses more than two
layers, net classes or another of the newer features is format 2.0, which the
app does not read yet: it refuses such a file with a plain message (see
[Tracing](#tracing)).

Add a KiCad board with `gridrouter.kicad_trace.dump_board`. See
[Tracing](#tracing) below for the details and
[docs/TRACE_FORMAT.md](docs/TRACE_FORMAT.md) for the file format.

## The router

A grid router for printed circuit boards, rewritten from Python to C. Routing a
real 4-layer KiCad board went from 16 to 38 minutes to about 11 to 17 seconds.
On the same inputs it gives the same routes as the Python version. In the
benchmark it is about 67x faster: the whole test board takes 1.27 s instead of
84.9 s, with an identical result (see the
[benchmark table](#speed-testsbenchpy) below).

It is a grid (maze) router for Python scripts that generate KiCad boards: two
copper layers by default, 2 to 8 with `layers=` (see [Layers](#layers)). It
re-implements the pure-Python router that was first written inside
the board generator of the [Bluetooth OBD-II dongle](https://github.com/teklabsdigital/hw-obd2-dongle) project.
With its default settings the behaviour is the same: on the same inputs it
returns the same paths, costs, rip-ups and failures, as checked by the tests.
It runs about 67x faster on the benchmark board. The dongle's board generator
now uses this library to route its real board. Everything added since (more
layers, net classes, planes, fixed copper, locks, reservations, the escape
planner) is off until you use it.

The A* search, the occupancy grids, claiming and rip-up are in C
(`gridrouter/gridrouter.c`, loaded with `ctypes`). Bookkeeping and the per-net
driver logic stay in Python.

- No dependencies: standard-library Python 3.9+ and a C compiler (`cc` on macOS
  and Linux; on Windows MSVC `cl`, MinGW-w64 `gcc` or LLVM `clang`).
- Does not import `pcbnew`. The router returns plain lists of segments and vias.
  An optional helper (`gridrouter.kicad.emit`) turns them into KiCad objects.
- The shared library is compiled automatically on first use (the first
  `Router()`, or `gridrouter.build()`), and again whenever `gridrouter.c` /
  `gridrouter.h` is newer than it. On macOS it is a
  universal (arm64 + x86_64) dylib, so it loads in the system Python and in
  KiCad's bundled Python 3.9, native or under Rosetta.

### Quick start

Clone the repository (into a folder named `router` if you use it with the
dongle, see [Build and test](#build-and-test)) and run Python from its root.
The first `Router()` compiles the library.

```python
import gridrouter

r = gridrouter.Router(60, 40, 0.1)          # 60 x 40 cells of 0.1 mm
nx = r.NX

# two pads of net 1 on F.Cu (layer 0): net, layers, centre, then the pad's rectangle, in mm
r.add_pad(1, (0,), 1.0, 1.0, 0.9, 0.9, 1.1, 1.1, 0)
r.add_pad(1, (0,), 4.0, 3.0, 3.9, 2.9, 4.1, 3.1, 0)
r.snapshot()                                # everything so far becomes permanent

# each pad: (x, y, layers, [(layer, cell index)], label)
pads = [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
        (4.0, 3.0, (0,), [(0, 30 * nx + 40)], "A.1")]
ripped = r.route_net(1, "A", pads, False, 0)    # names of nets ripped up to make room
segments, vias = r.routes()                 # [(layer, x0, y0, x1, y1, width, net)], [(x, y, net)]
```

`gridrouter.kicad.emit` writes `segments` and `vias` into a `pcbnew` board.
The [Model](#model) section explains what the router does, and the
[API reference](#api-reference) lists every parameter and method.

## Documentation

- [viewer/README.md](viewer/README.md): Visual Gridrouter in full: layout,
  build and test targets, every app feature, playback, live following,
  inspecting, drawing and performance figures.
- [docs/TRACE_FORMAT.md](docs/TRACE_FORMAT.md): the trace file format,
  versions 1.0 and 2.0, the only contract between the recorder and the viewer.
- This README's reference sections: the [Model](#model), the
  [API reference](#api-reference), [Tracing](#tracing),
  [Deviations](#deviations) from the reference router,
  [Test and benchmark results](#test-and-benchmark-results),
  [Platforms](#platforms) and [What is untested](#what-is-untested).
- [CLAUDE.md](CLAUDE.md) and [viewer/CLAUDE.md](viewer/CLAUDE.md): the rules
  for AI assistants working on this repository, including the test gates
  for each kind of change.
- [examples/record_bench.py](examples/record_bench.py): a complete recording
  without KiCad.

## Layout

```
router/
  gridrouter/__init__.py    Router class, build-on-first-use, cost-table and class-table helpers
  gridrouter/gridrouter.c   C core: grids, levels, claims, ownership / rip-up, A* searches, plane checks
  gridrouter/gridrouter.h   C API
  gridrouter/kicad.py       optional: write routes() into a pcbnew BOARD (pcbnew passed in)
  gridrouter/escape.py      optional: the fine-pitch escape planner (plan, report, apply)
  gridrouter/recorder.py    optional tracing: TracedRouter, Recorder, load_traced() (see Tracing)
  gridrouter/tracefile.py   trace file writer and reader, BoardWriter, check / replay, command line
  gridrouter/kicad_trace.py optional: dump a pcbnew BOARD into a trace (pcbnew passed in)
  docs/TRACE_FORMAT.md      the trace file format, versions 1.0 and 2.0 (2.0: section 18)
  docs/assets/              the screen recording, animation and pictures in this README
  examples/record_bench.py  record a trace of the benchmark board (or a small one) without KiCad
  tests/ref_router.py       the oracle: the original pure-Python Router, copied unchanged (constants configurable)
  tests/ref_router_ml.py    the oracle generalised to N layers, levels and the newer options
  tests/common.py           random-scene helpers shared by the tests
  tests/test_*.py           the test files (see Tests)
  tests/boards/             the real-board driver, KiCad file readers and the dongle generator's reference run
  tests/run_all.py          runs the test suite
  tests/run_traced.py       runs the suite again with TracedRouter and a recorder in place of Router
  tests/bench.py            timing on a 501 x 361 grid, C vs oracle
  Makefile                  convenience targets (build, test, test-kicad, test-boards, bench)
  viewer/                   Visual Gridrouter, a native app that replays trace files (viewer/README.md)
```

## Build and test

Nothing to install. Clone the repository into a folder named `router`, the name the dongle expects next to it. Then run any of these commands from the `router` folder:

```sh
git clone https://github.com/teklabsdigital/hw-gridrouter router
cd router

python3 -c "import gridrouter; gridrouter.build()"   # compiles the library if needed (macOS: gridrouter/libgridrouter.dylib)
make                                    # same, via make
python3 tests/run_all.py                # all tests (~1-2 min); GRIDROUTER_TEST_SCALE=0.2 for a quick run
make test-kicad                         # the same tests in KiCad's Python (includes the pcbnew emit and board dump tests)
python3 tests/run_traced.py             # the suite again with TracedRouter and a recorder (slower; see Tracing)
make test-boards                        # real-board tests KA-1..KA-7 in KiCad's Python (needs GRIDROUTER_KA_DIR, see below)
python3 tests/bench.py                  # benchmark; add --full-oracle to also route the whole board in Python
python3 tests/bench.py --strict         # the same with the 4-direction (GEN_PCB_STRICT=1) tables
```

Commands written as `VAR=value command` are for macOS and Linux shells. In Windows PowerShell, set the variable first, for example:

```powershell
$env:GRIDROUTER_TEST_SCALE="0.2"; python tests\run_all.py
```

The PowerShell form has not been tried.

On macOS the build command is

```sh
cc -O2 -std=c99 -Wall -Wextra -dynamiclib -arch arm64 -arch x86_64 -o gridrouter/libgridrouter.dylib gridrouter/gridrouter.c
```

The build can be changed with environment variables:

- `CC`: the compiler.
- `GRIDROUTER_ARCHS`: the architectures, default `"arm64 x86_64"`.
- `GRIDROUTER_CFLAGS`: extra flags.
- `GRIDROUTER_LIB`: where the library goes. Set this if the router folder is
  read-only, or to use a library you built yourself.

The library is written to a temporary name and then renamed, so a running
process keeps its old copy. On Linux the same code builds a `.so`
(`-shared -fPIC`). See [Platforms](#platforms) for Windows and for what has
actually been run.

### Tests

`tests/ref_router.py` is the original pure-Python router, kept unchanged: it is
the specification. `tests/ref_router_ml.py` is the same router generalised to N
layers, levels and the newer options; `test_ref_ml.py` proves it gives exactly
the results of `ref_router.py` at the defaults. Most tests build the same scene
in the C router and in an oracle and compare everything after every step.

`python3 tests/run_all.py` runs these files, each in its own Python
(`GRIDROUTER_TEST_SCALE=0.2` makes the random suites five times smaller):

| File | What it checks |
|---|---|
| `test_api.py` | API details and error handling; `skip_joined_stubs` |
| `test_search.py` | the C search against `ref_router.py` on random boards, every mode, both direction tables |
| `test_ripup.py` | incremental rip-up: ripping a net against a fresh router; whole runs with rip-up against the oracle |
| `test_kicad_emit.py` | `gridrouter.kicad.emit` on an in-memory board, 2 and 4 layers (KiCad's Python only; skipped elsewhere) |
| `test_trace.py` | the trace hook against the oracle, `Router` against `TracedRouter` (`test_signatures`), the file format 1.0 and 2.0, the reader's checks |
| `test_kicad_trace.py` | `kicad_trace.dump_board` on in-memory boards (its board tests need KiCad's Python) |
| `test_reports.py` | search status, failure reasons, fallbacks, the `rip_budget` warning, the per-net rip budget, the `rip_cycle` warning |
| `test_novia.py` | the planted test: the caller's `novia = 2` mask leaks a via after a rip-up; the `no_via` option holds |
| `test_stackup.py` | `kicad_trace.flatten_stackup` and the stack-up `dump_board` writes (no `pcbnew`) |
| `test_ref_ml.py` | `ref_router_ml.py` against `ref_router.py` at 2 layers: searches, rip-up, routed boards |
| `test_search_ml.py` | the general search `rt_search_ml` against `ref_router_ml.py` at 2, 3, 4, 6 and 8 layers (every query field), and against `rt_search` at 2 layers |
| `test_force_ml.py` | `test_search.py`, `test_ripup.py`, `test_trace.py` and `test_netopts.py` again with `GRIDROUTER_FORCE_ML=1`, so every search goes through `rt_search_ml` with the same results |
| `test_layers.py` | the N-layer router: step rows, layer modes, `layer_cost`, vias on every layer, whole boards at 4 and 8 layers against `ref_router_ml.py`; `Router(layers=[{}, {}])` routes like `Router()` |
| `test_netopts.py` | per-net settings (`set_net`): `no_via`, the per-net via cost, precedence, the legacy path when nothing is set, whole boards at 2, 4 and 8 layers against `ref_router_ml.py` |
| `test_lock_reserve.py` | locked nets and reservations: whole boards at 2 and 4 layers and in class mode against `ref_router_ml.py`; unlocking and releasing give exactly the router that never locked or reserved; refusals, `snapshot()`, the relax ban, `block_vias`, recording |
| `test_classes.py` | net classes: `R(s)`, `class_table`, the 2-level table against `ref_router.py`, random tables against `ref_router_ml.py` at 2 and 4 layers, an exact clearance check in mm, fallback, pad zones, no-via planes |
| `test_links.py` | links layers and planes: `rt_plane_split` against a flood fill, the neck test against a brute-force shrink, links searches against `ref_router_ml.py`, refusals and retries, drops, areas, `use_links`, recording |
| `test_fixed.py` | fixed copper: exact claims against a `Fraction` brute force, the join stub, permanence, `cluster`, a 0.4 mm pitch escape, locks, snapshot, planes, recording |
| `test_escape.py` | the escape planner on a synthetic QFN and TSSOP sides: every outcome and refusal (each re-measured), the plane check, `apply` in both modes then routing, two `PYTHONHASHSEED` values |

`GRIDROUTER_FORCE_ML=1`, set when a `Router` is made, sends every `search()` of
the default router through `rt_search_ml` instead of `rt_search`. It is for
tests only: `test_force_ml.py` uses it to keep the two searches from drifting
apart.

The other commands:

- **`make test-kicad`** runs `run_all.py` in KiCad's Python (the path in the
  Makefile is the macOS one), so the `pcbnew` tests run too.
- **`python3 tests/run_traced.py`** runs `test_api.py`, `test_search.py`,
  `test_ripup.py`, `test_kicad_emit.py`, `test_layers.py`, `test_novia.py`,
  `test_netopts.py`, `test_lock_reserve.py`, `test_classes.py`, `test_links.py`,
  `test_fixed.py`, `test_escape.py` and `test_reports.py` again with
  `TracedRouter(check=True)` in place of `Router` and a recorder on every router.
  Each trace is read back and checked: the replayed copper, fixed copper,
  reservations and rip budgets must equal the router's. It is a separate, slower
  gate, not part of `run_all.py`.
- **`make test-boards`** runs the real-board tests, below. It is not part of
  `run_all.py` or `make test-kicad`.
- **`python3 tests/bench.py`** times the C router against the oracle (see
  [Speed](#speed-testsbenchpy)).

### Real-board tests

`make test-boards` runs `tests/test_boards.py` in KiCad's Python: the known-answer
tests KA-1 to KA-7 on real boards of the OBD-II dongle's second board. It is separate
from `run_all.py` and `make test-kicad`. The boards are not in this repository: set
`GRIDROUTER_KA_DIR` to the folder that holds them (the dongle's evidence folder, with
its `hwtmp/` and `commits/` folders). Without it, the board tests are skipped with
that reason, and only the KA-7 stack-up test and the file-reader tests run. The
evidence folder is read-only: the tests copy what they need to a temporary folder
and never write into it.

```sh
GRIDROUTER_KA_DIR=/path/to/evidence make test-boards
```

Each board test copies a board and its project files to a temporary folder, routes it
with `tests/boards/driver.py` (a port of hw-skills' `pcblib.Driver` that uses only the
public API), writes the result, fills the zones, runs `kicad-cli pcb drc` and the
evidence folder's own plane check, and writes `report.json` and `report.txt`. A summary
of all runs goes to `figures.json` and `figures.txt`, in `GRIDROUTER_KA_OUT` if that is
set, else in a new temporary folder whose path is printed. KA-1 routes the BR-02-68 user
board in class mode at 0.05 mm on four layers (the driver's `layers="planes"`: In1 and In2
links layers carrying the GND and +3V3 planes, outlines from the zones, the /+3V3_U1
island kept out), with U2's escape planned and laid in reserve mode (`escape="U2"`) and
every GND / +3V3 cluster dropped to its plane; its input deviations (AE1 moved 0.187 mm
to its BR-02-69 position, seven nets' copper taken from the BR-02-69 run board as fixed
copper) are set up by the test and reported. It fails unless it reaches at most 2
unconnected, `planes.py` passing and 0 `track_width` violations. KA-2 plans U2's escape
on the stripped BR-02-62 board, commits it and routes nothing else: every pin must have
escaped or been refused with an allowed reason, the escapes must keep every clearance
(the test's own geometry and KiCad's DRC), and every refusal's audit is re-measured.
KA-3 and KA-4 route in class mode (the driver's `classes`
option: the folded class table becomes the router's) and fail on any `track_width`
violation or a class laid at another width. KA-6 keeps the BR-02-70 user board's copper
as fixed copper (the driver lays every track and via with `add_fixed_segment` /
`add_fixed_via`), deletes both end segments of the first net (by name) whose copper is
one chain of three or more segments, checks with KiCad's connectivity that the middle
piece is an island, routes in class mode at 0.05 mm, and passes when the piece is
joined, every other item is unchanged by UUID, ends, width and layer, and KiCad reports
0 unconnected. A full run takes several minutes.

**`make test-boards` fails today, on KA-1, by design.** KA-1 reaches 16
unconnected items against its target of at most 2; its other three targets
(`planes.py`, 0 `track_width`, the per-pin report) are met, and so are KA-2 to
KA-7. The test stays strict until the target is met. See
[What is untested](#what-is-untested) for the causes.

## Model

This section explains what the router does. The [API reference](#api-reference)
lists every argument and default. The first part is the model of the reference
router, which the default `Router` keeps exactly. The rest is newer and off
until you use it:

- [Layers](#layers): 2 to 8 layers, each of mode `route`, `links` or `none`, and
  planes (`plane_net`) on `links` and `none` layers;
- [Net classes and levels](#net-classes-and-levels): a width, clearance and via
  size per class, one grid level per kind of victim;
- [Per-net settings](#per-net-settings): `no_via`, `via_cost`, `cls`,
  `allow_fallback`, `use_links` and `max_rips`;
- [Locked nets](#locked-nets): copper that stays as it is;
- [Fixed copper](#fixed-copper): copper already on the board;
- [Reservations and `block_vias`](#reservations-and-block_vias): room kept free
  for one net, and areas with no vias;
- [Escape planner](#escape-planner): how each pin of a fine-pitch part gets out;
- [Reports and warnings](#reports-and-warnings): why a pad failed, what fell
  back, and what went wrong while routing.

### The grid, the search and rip-up

- **Grid.** `nx` by `ny` cells with pitch `cell` mm (0.1 mm in gen_pcb.py). A
  cell is `idx = j * nx + i`, at (i * cell, j * cell) mm. There are two signal
  layers: 0 = F.Cu, 1 = B.Cu (with `layers=`, 2 to 8 layers, top to bottom; see
  [Layers](#layers)).
- **Occupancy.** Each layer has two levels. `T` marks where the centre of a
  thin track may not go. `W` does the same for a wide track or a via. A cell
  holds 0 (free), a net number (only that net may use it) or `BLOCK` = 2^30.
  When a second net claims a cell, it becomes `BLOCK`. `novia` marks cells
  where a via centre is not allowed.
- **Search.** A* from a set of `(layer, idx)` sources to a set of targets. The
  state is (layer, cell, incoming direction). Costs:
  - each step costs `STEP[layer][dir]`;
  - a bend adds `TURN[incoming][outgoing]`, and reversing is forbidden;
  - a layer change adds `via_cost` (`layer_cost[from][to]` with `layers=`; a
    net's own via cost, see [Per-net settings](#per-net-settings)),
    and only where `via_ok`;
  - an optional goal heuristic `max(0, a*max(dx,dy) + b*min(dx,dy) - c)`.

  Modes:
  - `max_cost`;
  - `via_goal`: stop at the first cell where a via fits, or at a target;
  - `relax`: the path may pass cells claimed by other nets since `snapshot()`,
    at `rip_cost` per cell, but never cells claimed before the snapshot.
- **commit.** Claims discs along a path. The radii depend on the track width
  plus `power` extra cells. It records grid edges, pad stubs and vias.
  `add_via` claims every layer and marks `novia` around the via.
- **Rip-up.** `route_net` grows a tree pad by pad. If a pad cannot be reached,
  it searches again with `relax=True`, rips up the nets that own the contested
  cells, and returns their names so the caller can queue them again.

### Layers

`Router(nx, ny, cell, layers=[...], layer_cost=...)` routes on 2 to 8 copper
layers, listed from top to bottom. Each layer has a mode:

- `"route"` (the default): tracks may run on it.
- `"links"`: short links only, near the pads they join, inside the layer's areas
  ([Links layers and planes](#links-layers-and-planes)).
- `"none"`: never on a path. Use it for a plane layer you do not route. A via
  still claims it and is still checked against it.

A `"links"` or `"none"` layer may carry a plane of one net (`plane_net`). The
router then keeps that plane in one piece: on a `"links"` layer against links
and vias, on a `"none"` layer against vias.

Without `layers` and `layer_cost` the router is the 2-layer router of the
reference (`rt_new`, `rt_search`). With either of them it is built with the
general C core (`rt_new_ml`, `rt_search_ml`), which gives the same results at
2 layers: `Router(layers=[{}, {}])` routes boards exactly like `Router()`
(`tests/test_layers.py`).

Each layer is a dict; every key is optional:

| Key | Default | Meaning |
|---|---|---|
| `name` | `F.Cu`, `In1.Cu` ... `In<n-2>.Cu`, `B.Cu` | the layer's name; `gridrouter.kicad.emit` finds the KiCad layer by it. Names must be unique |
| `dir` | `"x"` for layers 0, 2, 4 ..., `"y"` for 1, 3, 5 ... | the preferred direction: `"x"`, `"y"` or `None` (no preferred direction: every straight step costs its base cost) |
| `wrong_way` | the `wrong_way` argument | multiplier for a straight step across the preferred direction |
| `diagonal` | the `diagonal` argument | multiplier for a diagonal step |
| `mode` | `"route"` | `"route"`: tracks may run on it. `"links"`: short links only, near the pads they join, inside the layer's areas, and never splitting its plane (see [Links layers and planes](#links-layers-and-planes)). `"none"`: never on a path (a plane or a layer you do not route); a via still claims it and is still checked against it |
| `areas`, `link_max` | every cell, 3.0 | `"links"` layers only: where links may run, and the longest link in mm ([Links layers and planes](#links-layers-and-planes)) |
| `plane_net`, `outline`, `keepout`, `min_neck`, `clearance`, `antipad` | none | `"links"` and `"none"` layers only: the layer's plane ([Links layers and planes](#links-layers-and-planes)) |

Any other key, a bad value, fewer than 2 or more than 8 layers, or every layer
`"none"` raises `ValueError`. An explicit `step` (one row per layer) overrides
the rows built from the dicts.

`layer_cost` is the cost of a via from one layer to another (one layer change
in the search; a via always spans every layer of the board):

- `None` (default): `via_cost` for every pair;
- a number: that cost for every pair;
- an `nl` x `nl` matrix: `layer_cost[a][b]` from layer `a` to layer `b`; the
  diagonal is not used; it may be asymmetric;
- `{"per_layer": [c0, c1, ...]}`: `via_cost + c[a] + c[b]`.

Costs are whole numbers from 0 to 2^31 - 1.

The 2-level calls at N layers:

| Call | At N layers |
|---|---|
| `add_pad(net, layers, ...)`, `claim_rect(net, layers, ...)` | `layers` may name any layers, `0` to `NL - 1` |
| `claim_disc(net, layer, ...)`, `block_cells(layer, ...)` | any one layer |
| `block_rect(...)` | every layer, and `novia` |
| `add_via`, `commit(..., end_via=True)` and the vias of `search` | claim every layer (a through via) |
| `via_ok(idx, net)` | checks the W grid of every layer, `"none"` layers included |
| `owners(level, path)`, `path_free(level, path, net)` | cells on any layer |
| `search`, `route_net`, `drop_to_plane` | sources and targets on any layer; a state on a `"none"` layer is never entered |
| `edges`, `stubs`, `vias`, `routes()` | `edges[net]` has one set per layer; `routes()` segments carry the layer number |
| `rip`, `rebuild`, `snapshot`, the edge frame | every layer |

`search()` and `route_net()` take `no_via` and a via cost of their own (see
[Per-net settings](#per-net-settings)). There is no per-search
layer mask in `search()`; the C core has one (`rt_search_ml`'s query), which
links layers use ([Links layers and planes](#links-layers-and-planes)).

`gridrouter.make_step(dirs, wrong_way, diagonal, prefer=("x", "y"))` builds one
row per entry of `prefer` (`"x"`, `"y"` or `None`); `wrong_way` and `diagonal`
may be lists with one value per row. With the old three arguments it gives the
old two rows. `gridrouter.default_layer_names(nl)` gives the default names.

`gridrouter.kicad.emit` maps router layers to KiCad layers by name (see
[Module-level names](#module-level-names)).

#### Links layers and planes

A layer of mode `"links"` holds short links: a net may dive onto it
near a pad, run a short way and come back. It may also carry a plane of one
net (a ground pour, say), which the links must not cut in two.

```python
r = gridrouter.Router(nx, ny, 0.1, layers=[
    {},                                                   # F.Cu
    {"mode": "links", "plane_net": 1, "link_max": 3.0},   # In1.Cu: GND plane, links
    {"mode": "none"},                                     # In2.Cu: not routed
    {}])                                                  # B.Cu
```

Keys of a `"links"` layer (all optional, except that the plane keys need
`plane_net`; a layer of mode `"none"` takes the plane keys, not `areas` or
`link_max`):

| Key | Default | Meaning |
|---|---|---|
| `areas` | every cell | where links may run: polygons in mm (`[[(x, y), ...], ...]`, each filled by the even-odd rule, their union) or a cell mask (bytes of `nx * ny`) |
| `link_max` | 3.0 | the longest link in mm (a run of the path on this layer, summed step by step) |
| `plane_net` | none | the plane's net (an int > 0); without it the layer has no plane |
| `outline` | every cell | where the plane is, as `areas` |
| `keepout` | none | cells taken out of the outline, as `areas` |
| `min_neck` | 1.0 | mm; a neck this narrow or narrower counts as a split (0: no neck test) |
| `clearance` | 0.2, or each class's | mm between the plane and other copper; in class mode the larger of this and the class's clearance |
| `antipad` | derived | mm, the radius a via of another net clears in the plane: a number, `{class: mm}` (class mode), or none: `pad_novia - 0.1 + clearance` (the via's radius plus the clearance), in class mode `max(via_dia / 2 + clearance, drill / 2 + hole_clearance)` of the via's class |

**Plane cells.** The plane is the outline's cells (centres inside it) less
the cells other nets' copper cuts:

- a track of another net on the plane's layer: a disc of `track / 2 +
  clearance` (rounded up as `clearance_radius` does) around each path cell,
  plus `power` cells;
- a via of another net (any layer: vias go through): a disc of the antipad;
- a pad of another net on the plane's layer: its rectangle grown by the
  clearance (+ `cell * power`).

The plane's own net cuts nothing. `claim_rect`, `claim_disc`, `block_rect` and
`block_cells` do not cut the plane. The cuts are kept like the no-via grid:
`snapshot()` makes them permanent and `rip(net)` gives back what the net cut.
`cut_planes` holds a live view of each plane's cuts (non-zero: cut), and
`plane_pieces()` returns `[(layer, plane_net, raw, eroded)]`: the plane's
pieces now, counted 4-connected, raw and at the neck test (`eroded`: the most
pieces at any of its levels; see [The neck test](#the-neck-test)).

##### The neck test

The check it stands for is `planes.py`'s (the hw-skills plane check): a
plane's copper, shrunk by `s = min_neck / 2` (KiCad's `Inflate(-s)`, round
corners), must stay in one piece. A neck narrower than `min_neck` splits it,
and so does a pocket of copper wider than `min_neck` joined to the rest only
through such a neck; a sliver that vanishes is not a split. The router has
only its cells, so it counts pieces at a band of levels rather than at one:

- `d(c)`: for each plane cell, the exact Euclidean distance, in cells, to the
  nearest cell that is not a plane cell (the grid's outside counts as one).
- For each integer level `v` from `lo2` to `hi2` (squared distances in
  cells), the 4-connected pieces of the plane cells with `d(c)^2 >= v`. One
  distance transform and one union-find pass that takes the cells from the
  highest level down give every level at once: O(nc), as a single erosion would be.
- A path or via is refused if the raw count or the count at any one level
  goes up (`rt_plane_split`; `eroded` is the most pieces at any level).

The levels come from the geometry (`gridrouter.neck_levels`, integer
nanometres, each rounding the safe way). Let `K` be the plane's non-copper
in the router's own model (outside the outline, and the cut discs, pad
rectangles and fixed-copper capsules at their exact mm sizes), `f(p)` the
distance from a point `p` to `K`, and `S = {p : f(p) >= s}` the shrunk
copper. Two facts tie the cells to `f`:

1. Every cell that is not a plane cell lies within `e` of `K`. `e` is the
   largest amount by which a cut disc's cells reach past its circle: a disc
   of `rho` cells clears the cells with `dx^2 + dy^2 <= rho^2 + rho`
   (`clearance_radius` rounds up), so `e` is `sqrt(n) * G - r` for the
   largest sum of two squares `n <= rho^2 + rho`, over the plane's track and
   via radii. Pad rectangles, fixed copper and the outline clear only cells
   inside the true shape (0); a fixed via cut at `max(w / 2 + clearance,
   antipad)` where the antipad given is smaller adds that difference.
2. Every point of `K` lies within `sqrt(2) * G` of a cell that is not a
   plane cell (true for any cut shape whose inner radius is at least `G /
   sqrt(2)`, and for the outline's outside: step `G / sqrt(2)` inwards, and
   the nearest cell centre is in the shape).

So for a cell centre `x`: `d(x) * G - sqrt(2) * G <= f(x) <= d(x) * G + e`.

- **Low level** `lo = s - e - G / sqrt(2)`. Each piece of `S` touches a set of
  grid squares whose centres are 4-connected (where a piece passes a square's
  corner, all four squares at that corner touch it), and each such centre is
  within `G / sqrt(2)` of `S`, so `f >= s - G / sqrt(2)` there and `d * G >=
  lo`. Each piece of `S` lies in one piece at level `lo`: two pieces of `S`
  that no piece at level `lo` joins are counted.
- **High level** `hi = s + sqrt(2) * G + G / 2`. A cell with `d * G >= hi` has
  `f >= s + G / 2`, so it and the segment to a 4-neighbour with the same
  property lie in `S`. Each piece at level `hi` lies in one piece of `S`: two
  pieces of `S` that each hold a cell at level `hi` are counted.
- **Between.** Let a piece of `S` have inscribed radius `m` (its largest `f`)
  and join a piece of larger `m` at level `sigma` (the highest `t` at which
  they are joined in `{f >= t}`; `sigma < s <= m`). Its best cell has `d * G
  >= m - e - G / sqrt(2)`, and every 4-path of cells to the other piece passes
  a cell with `d * G <= sigma + sqrt(2) * G + G / 2`. If `m - sigma > hi -
  lo`, some level between `lo` and `hi` separates them, and the router counts
  the split.

What it leaves open: a piece with `m - sigma <= hi - lo` (about `2.6 * G +
e`), that is a pocket at most that much over the shrink size behind a neck at
most that much under `min_neck`, may be missed. What it costs: necks up to
about `2 * hi` wide and pockets down to `lo` may be refused although
`planes.py` would pass them. At 0.05 mm cells and `min_neck` 1 mm, a plane
whose only cut disc is a 0.35 mm antipad (7 cells) has levels 82 to 142
(0.45 to 0.60 mm); a single erosion at `s` would be at 121 (0.55 mm).

`tests/test_links.py` (`NeckVsShrink`) checks this against a brute-force
shrink of the exact copper (a sample grid of 0.01 mm): necks of 0.98 and
1.02 mm, pockets of 0.52, 0.48 and 0.30 mm, the KA-1 pocket, and random via
fields; every split of the shrink is counted, or lies within the band.

The guarantee is about the router's model. The copper KiCad fills is that
model only if the plane clearance and antipads are KiCad's own: a larger
antipad than KiCad's knock-out hides pockets (KA-1's at U2: KiCad knocked
the vias out at 0.35 mm, the router at 0.425 mm, and its own copper had no
pocket), a smaller one hides necks. KiCad's arc approximation (about 0.005
mm) is not counted. Without planes nothing here runs.

**Links.** In each search of a net, a links layer's cells are limited to its
areas within `link_max` (straight-line) of a seed: in `route_net`, the pad
being reached and the pads already joined; in any other search, every source
and target cell. A path found is then checked, in this order:

1. a run on a links layer longer than `link_max` is refused (`link_too_long`);
2. a run that would raise a plane's piece count (raw, or at any level of the
   neck test) is refused (`link_split`);
3. a new via that would raise a plane's piece count is refused (`via_split`).

A refused run is banned (its cells, on that layer) and the pad searched again;
a refused via bans the via sites within its antipad of it (no layer change
starts there, and `drop_to_plane` does not end there). `route_net` searches a
pad again up to `link_retries` times (default 4); at the next refusal it
searches once more with the links layers masked out, and if that is refused
too or finds nothing, the pad fails with the last refusal's reason. The bans
of a pad hold for all of `route_net`'s attempts at it (the relaxed ones too). `drop_to_plane` bans and searches again up to
16 times per width (per class), then fails the pad.

A caller's own `commit` or `add_via` is laid as asked; if it splits a plane,
a `plane_split` warning says so. At the first `route_net` or `drop_to_plane`,
a plane already in more than one piece gives a `plane_baseline` warning.

`r.set_net(net, use_links=False)` keeps a net off every links layer (default
`True`; only on a router with a links layer). `r.links` lists every run of 2
or more cells laid on a links layer: `(name, net, layer, length_mm, ends)`,
`name` the `route_net` (or `drop_to_plane`) name, `None` for a caller's
`commit`, `ends` the run's two end cells. Ripping a net removes its runs.

Without a links layer nothing here runs, and every search takes the same code
path as before. A links layer with no plane and a `link_max` longer than the
board is searched as a route layer.

**A plane on a layer of mode `"none"`.** Such a layer carries no tracks, so
only vias cut its plane (and pads and fixed copper on it): a new via that would
raise its piece count is refused (`via_split`) and searched again as above,
and a caller's `add_via` or `add_fixed_via` is laid with a `plane_split`
warning. There are no links and no `link_too_long` or `link_split` refusals.
A layer of mode `"none"` without `plane_net` is as before: no plane, nothing
checked.

**Tracing.** A router with links layers is recorded in trace format 2.0 only:
a `PLNE` chunk with the layers, the cut radii and the masks, each search's
layer mask, bans, via bans, links mask and seeds in `SRCH`, and `use_links` in
`NSET` (`docs/TRACE_FORMAT.md` section 18.14).

### Net classes and levels

`Router(nx, ny, cell, classes={...}, rules={...})` routes each net at
the width and clearance of its class, with vias of its class's size. Without
`classes` nothing changes: the results, the speed and the trace bytes are
those of before.

```python
r = gridrouter.Router(nx, ny, 0.1, classes={
        "Default": {"track": 0.2, "clearance": 0.15, "via_dia": 0.6, "drill": 0.3},
        "Power":   {"track": 0.5, "clearance": 0.2, "via_dia": 0.8, "drill": 0.4,
                    "fallback": "Default"}},
    rules={"hole_clearance": 0.25, "hole_to_hole": 0.25, "edge_clearance": 0.3})
r.set_net(5, cls="Power", allow_fallback=True)    # before net 5's add_pad calls
```

**The table.** Each class has `track` (width), `clearance`, `via_dia` and
`drill` in mm, all required (`drill < via_dia`), and an optional `fallback`,
the name of another class. A net's class is set with `set_net(net, cls=name)`;
a net never set is of the default class: `"Default"` if the table has one, else
the first class. Set a net's class before its `add_pad` calls: a pad's margins
come from the class its net has then.

**Rules** (all in mm; missing keys take the default):

| Rule | Default | Meaning |
|---|---|---|
| `hole_clearance` | 0.25 | a drill hole to other copper |
| `hole_to_hole` | 0.25 | between two drill holes (any nets) |
| `via_pad_dist` | 0 | a via's copper to another net's pad, at least (on top of the clearances) |
| `edge_clearance` | 0.3 | copper to the board edge (the grid border); `None`: no edge frame |
| `pad_clearance` | `None` | a pad's clearance, at least (`None`: its net's class clearance) |

**Levels and radii.** The router keeps one grid level per kind of victim: one
for each distinct (track half-width `h`, clearance `c`) of the table, and one
for each distinct via (`h_via`, `c`, `via_dia`, `drill`), where a via's
half-width over its clearance is

    h_via = max(via_dia / 2 + c, drill / 2 + hole_clearance) - c

A claimer (a class's track, or its via) claims on each level the cells closer
than

    s = h_claimer + max(c_claimer, c_victim) + h_victim

to each of its cells, a disc of radius `R(s)` cells:

    R(s) = the smallest r with r*r + r >= ceil((s / cell)^2) - 1

(computed in integer nanometres; a disc of radius `r` holds the cells with
`dx*dx + dy*dy <= r*r + r`, so it holds every cell whose centre is closer than
`s`). With `edge_safe` (the default in class mode) `r` is raised until no
8-direction step between two cells outside the disc passes closer than `s`
(1.0 cells: `R` 0, edge-safe 1; 3.6 cells: `R` 3, edge-safe 4). A class's
track searches on its own track level, and its vias need its via level free on
every layer. Levels whose radius column (every claimer), pad margins and edge
margin are identical are merged; `merge_levels=True` instead merges every via
level into the widest track's level (the 2-level router's layout). The C core
has at most 8 levels: a table that needs more raises `ValueError`.
`gridrouter.class_table(classes, rules, cell, edge_safe, merge_levels)` gives
the levels and every radius without building a router, and
`gridrouter.clearance_radius(s, cell, edge_safe)` gives `R(s)`.

**Margins.** With `G` the cell pitch:

- a pad of class `k` claims on each level its rectangle grown by
  `max(c_k', c_v) + h_v + G/2` (the largest over the level's victims, plus
  `G * power`), with `c_k' = max(c_k, pad_clearance)`; on a via victim at
  least `via_pad_dist + via_dia / 2 + G/2`;
- the edge frame of each level is `edge_clearance + h_v + G/2` wide
  (`via_dia / 2` for a via victim);
- every pad keeps vias of every net, its own included, at least
  `max(via_dia / 2, drill / 2 + hole_clearance)` from its rectangle, on the
  plane of each via size (`add_pad(..., allow_vias=True)` leaves this zone out
  for that pad; also in the 2-level router, where it leaves out the `novia`
  rectangle). All margins are rounded to 1 nm.

**No-via planes.** There is one no-via plane per via size (at most 8;
`novia_planes`). A via of class `k` marks on plane `s` the disc of radius
`R(drill_k / 2 + hole_to_hole + drill_s / 2)` (not edge-safe: holes are
points), and a search of class `k` checks its own size's plane. The planes are
rebuilt on `rip`, like `novia`. The 2-level router keeps its one `novia`.
Writing 2 into `novia` around a call (the old no-via trick, see
[Per-net settings](#per-net-settings)) is not supported in
class mode; use `set_net(net, no_via=True)`.

**Searches and fallback.** `route_net` ignores `wide` in class mode. For
each pad it tries, in order: the net's class; its fallback class, only if the
net allows it (`set_net(net, allow_fallback=True)`, default `False`); the
class through other nets' copper (rip-up); and once more through copper, at
the fallback class if allowed, else at the class. Each fallback laid is
appended to `fallbacks` as `(name, label, class, fallback class)`. A net that
may not fall back is laid at its class's width or not at all; its failure
detail is `no path at class <name> width <w> mm`. `drop_to_plane` tries the
class, then the fallback class if allowed. `search(..., cls=None)`,
`commit(..., cls=None)` and `add_via(..., cls=None)` take a class name for one
call (`None`: the net's class); `log` entries hold the class name in the
`wide` slot, and `width[net]` is the widest class laid.

**Per-via sizes.** `routes(sizes=True)` gives each via as
`(x, y, net, via_dia, drill)`, the size of the class it was laid at (`None`,
`None` in the 2-level router); `routes()` is unchanged.
`gridrouter.kicad.emit` lays each via at that size when the router gives one,
else at its `via_dia` / `via_drill` arguments, as before.

**The 2-level calls in class mode** (level 0 is `T`, level 1 is `W`):

| Call | Class mode |
|---|---|
| `claim_rect(net, layers, ..., d_t, d_w)` | `d_t` on every track level, `d_w` on every via level; a merged level takes the larger |
| `claim_disc(net, layer, i, j, r_t, r_w)` | `r_t` on every track level, `r_w` on every via level; a merged level takes the larger |
| `block_cells(layer, ..., levels)` | level 0: every track level; level 1: every via level; any other level raises `ValueError` |
| `block_rect(...)` | every level and every no-via plane |
| `add_pad(..., power, allow_vias=False)` | the margins of the net's class (above) |
| `via_ok(idx, net)` | the via level and plane of the net's class |
| `owners(level, path)`, `path_free(level, path, net)` | level 0: the union (all free) over the track levels; level 1: over the via levels |
| `T`, `W`, `hardT`, `hardW` | levels 0 and 1 of the table (not "thin" and "wide"); every level is in `_grid[level][layer]` |
| `TRACK`, `TRACK_PWR`, `r_track`, `r_wide`, `r_via`, `r_via_space`, `pad_clear`, `pad_novia` | the default class's values (`TRACK_PWR`, `r_wide`: the widest class's), for reports and the trace's `RUN ` chunk |
| `commit`, `add_via`, `search` with `wide` | `wide` is not used; `cls` chooses the class |

**Tracing.** A class router is recorded in trace format 2.0 only: a `CLSS`
chunk with the class table, the class in `NSET`, `CMIT`, `VIA ` and `PAD `,
each search's level, via level and plane in `SRCH`, and every no-via plane in
`GRDS` (`docs/TRACE_FORMAT.md` section 18.13). A format-1.0 recorder refuses a
class router, and `add_pad(..., allow_vias=True)` on any router.

**Specification.** `tests/ref_router_ml.py` in class mode (given the table's
levels and radii) is the oracle; `tests/test_classes.py` checks the router
against it, and against `tests/ref_router.py` with the table that gives the
2-level router's constants (two classes of clearance 0.15 mm, tracks 0.2 and
0.5 mm, one 0.6 / 0.3 mm via, `merge_levels=True`, `edge_safe=False`). It also
checks every routed board of random tables with an exact clearance check in
mm (track to track, track to via, via to via, holes, pads, the edge; pad stubs
are checked as their pad).

### Per-net settings

`r.set_net(net, no_via=None, via_cost=None, cls=None, allow_fallback=None,
use_links=None, max_rips=None)` stores settings of one net (an int) that its
later searches use. `None` leaves a setting as it is, so calls add up;
`r.net_settings(net)` reads them back as a dict (the defaults for a net never
set). The settings stay until changed: `snapshot()`, `rip()` and `rebuild()`
keep them.

| Setting | Default | Meaning |
|---|---|---|
| `no_via` | `False` | `True`: the net's searches make no layer change and end at no via site, so the net gets no via from `route_net` or `search` (also after a rip-up). Its `drop_to_plane` routes nothing and fails the pad with reason `no_via` |
| `via_cost` | `-1` | the net's own via cost, a whole number from 0 to 2^31 - 1; `-1`: the router's via costs |
| `cls` | the default class | class mode only: the net's class ([Net classes and levels](#net-classes-and-levels)). Set it before the net's `add_pad` calls |
| `allow_fallback` | `False` | class mode only: the net may be laid at its class's fallback class ([Net classes and levels](#net-classes-and-levels)) |
| `use_links` | `True` | a router with a links layer only: `False` keeps the net off every links layer ([Links layers and planes](#links-layers-and-planes)) |
| `max_rips` | `-1` | the net's own rip budget, a whole number from 0 to 2^31 - 1: see below; `-1`: none of its own (only the router's `max_rips`) |

`net_settings(net)` always holds `no_via`, `via_cost` and `max_rips`; `cls` and
`allow_fallback` on a class router, `use_links` on a router with a links layer.

**The net's own rip budget (`max_rips`).** A rip-up is one relaxed search of
a `route_net` call that found a path (one increment of `rips`, whatever it
rips). A net with a budget `N` makes at most `N` rip-ups through its own
`route_net` calls between two `snapshot()` calls, on top of the router's
`max_rips` (both limits apply):

- The count is the net's, over all its `route_net` calls and names. It is
  **not** reset when the net is ripped or rebuilt (otherwise two nets ripping
  each other would never reach it), nor by `set_net`; `snapshot()` starts it
  again at 0, as it does `rips`.
- Once the count has reached the budget, the net's relaxed attempts are
  skipped. Its pads that then fail get the reason `rips_skipped`, with
  `detail` `net rip budget used up (n of N); ...` (`rip-up budget used up`
  comes first when the router's own budget is used up too).
- The rip-up that brings the count to `N` gives one `"net_rip_budget"`
  warning ([Reports and warnings](#reports-and-warnings)). Raising the
  budget later lets the net rip again, and warns again when the new budget is
  reached.
- Other nets are not affected: they rip as before, also the net itself.

A budget that is never reached changes nothing: routing is identical to a
router without it (`tests/test_reports.py` checks this against the oracle).
Recording: a 2.0 trace holds it in `NSET` (`docs/TRACE_FORMAT.md` 18.11); a
format 1.0 recorder refuses it.

**Per-call arguments.** `search(..., no_via=None, via_cost=None)` and
`route_net(..., no_via=None, via_cost=None)` take the same values for one
call. An argument that is not `None` wins over the net's
setting (`no_via=False` allows vias on a `no_via` net for that call,
`via_cost=-1` uses the router's costs); `None` takes the net's setting.

**The via-cost rule.** A net's via cost replaces the router's base via cost
(the `via_cost` argument, `VIA_COST`) and keeps each layer pair's extra over
it. A layer change from layer `l` to layer `m` costs

    max(0, net_via_cost + layer_cost[l][m] - VIA_COST)

- With the default `layer_cost` (`via_cost` everywhere), and so at 2 layers
  by default, that is simply the net's via cost.
- With `{"per_layer": [...]}` it is `net_via_cost + c[l] + c[m]`.
- With a number or a matrix given as `layer_cost`, the base is still the
  `via_cost` argument. A pair cheaper than that base can go below 0 when the
  net's cost is lower still: such a pair is **clamped at 0** (a free layer
  change), not refused, so a routing run never stops on it. A shifted cost
  above 2^31 - 1 is capped there, and a search that then overflows raises
  `RouterError` as any other.

**Use `no_via` instead of writing `novia`.** Before this option, a caller
kept a net free of vias by filling the live `novia` grid with 2 around one
`route_net` call (the dongle's CAN wires). That leaks:
`tests/test_novia.py` plants a rip-up during such a call, and `rt_rip` resets
the masked cells around the victim's former via to 0, so a later pad of the
same call gets a via there (documented finding, asserted by the test). The
same scenario with `set_net(N, no_via=True)` or `route_net(..., no_via=True)`
gives no via at all, also after the rip-up.

**Speed and results.** With nothing set and neither argument given, `search`
and `route_net` run exactly as before (`rt_search` on the default router,
with the same arguments; `tests/test_netopts.py` checks it). A search with
`no_via` or a via cost of its own runs on the general search
`rt_search_ml`, also on the default 2-layer router.

**`commit` and `add_via` on a `no_via` net** are not refused. `no_via` is a
setting of the net's searches; `commit` and `add_via` lay the copper the
caller gives them, as before, so a caller's own via, or a path from a call
with `no_via=False`, still goes in. A `no_via` search never returns a path
with a layer change, so `route_net` alone never gives such a net a via.

**Tracing.** Per-net settings are recorded in trace format 2.0 only (an
`NSET` chunk per `set_net` call, and each search's `no_via` and via cost in
its `SRCH`); a format-1.0 recorder refuses them (see [Tracing](#tracing)).

### Locked nets

`r.lock(net)` keeps one net's copper as it is; `r.unlock(net)` ends
that. `r.locked` is the sorted tuple of locked nets. `net` is an int from 1 to
`BLOCK - 1` (`ValueError` otherwise). Locking a locked net, or unlocking one
that is not locked, does nothing.

While a net is locked:

- **It is never ripped.** After `snapshot()` its claims count as permanent:
  they are folded into `hardT`, `hardW` and `hard_novia`, so a relaxed search
  (rip-up) cannot cross them and `route_net` never picks the net as a victim.
  A pad that could only be reached through it fails (see the reasons under
  [Reports and warnings](#reports-and-warnings)).
- **Its copper cannot change.** `route_net`, `commit`, `add_via`,
  `drop_to_plane` and `rip` on it raise `RouterError` before doing anything.
  `rebuild(drop)` skips the names whose net is locked: it rips nothing for
  them, keeps their `log` entries and returns them.
- Everything else goes on: other nets route, rip and commit, and permanent
  claims (`claim_rect`, `block_rect`, `block_cells`, `add_pad`) can be made.

`unlock(net)` gives exactly the state of a router that never locked the net:
the same grids, permanent grids, ownership and bookkeeping, also after
permanent claims made while it was locked (`tests/test_lock_reserve.py`).

**`snapshot()`** makes every claim permanent, the locked nets' too, and ends
every lock: `locked` is empty after it.

**Before `snapshot()`** every claim is permanent already. `lock` then only
records the net, so the calls above are refused until the snapshot ends the
lock.

**Direct grid writes.** Writing `T`, `W`, `novia`, `hardT`, `hardW` or
`hard_novia` directly on a cell that a locked net owns is not supported:
`lock`, `unlock` and `snapshot()` recompute such a cell from the claims and
lose the write. `snapshot()` warns when it finds one (warning kind
`"direct_write"`, a `GridrouterWarning` by default). Direct writes elsewhere
behave as before. A caller that protects a net by writing its code into
`hardT` / `hardW` (the dongle's `protect()`) should call `lock` instead.

**How it works.** The C core keeps, while any net is locked, a set of base
grids: the permanent claims only. Every permanent claim also writes them. On
`lock` and `unlock`, each cell the net owns is recomputed: the permanent value
is the base folded with the locked nets that own the cell, and the live value
is that folded with every owner, by the same claim rule `rip` uses. The base
grids are freed when no net is locked. With no net locked, the only extra
work is one test per permanent claim.

**Tracing.** Locks are recorded in trace format 2.0 only (a `LOCK` chunk per
call); a format-1.0 recorder refuses them (see [Tracing](#tracing)).

### Fixed copper

Copper that is already on the board (a user's tracks, a previous run's) is laid as
**fixed copper**. It stays where it is, other nets keep their clearance
from it, and `route_net` can join it.

```python
a = r.add_fixed_segment(net, layer, x0, y0, x1, y1, width)   # mm, router grid; returns a piece id
b = r.add_fixed_via(net, x, y, dia, drill)                   # a through via
entries = r.cluster(net, [pad_a, pad_b, a, b])               # route_net entries: pads and pieces merged
r.route_net(net, "N", entries, False, 0)
```

- **Arguments.** Coordinates are mm from cell (0, 0) and must lie on the grid (0 to
  `(NX - 1) * cell`); `width`, `dia` and `drill` are mm, `drill < dia`. A locked net
  raises `RouterError`. Each call returns the piece's id (0, 1, ... in the order laid).
- **Claims.** A piece is a capsule (a segment of half width `width / 2`; a via a disc
  of radius `dia / 2` on every layer). It claims, permanently, every cell whose centre
  lies closer than the level's claim distance to it, measured exactly in integer
  nanometres: legacy mode `width / 2 + pad_clear[level]`; class mode, per level, the
  largest `h + max(clearance, key clearance) + key half width` over the level's keys
  (`h = width / 2`; a via `max(dia / 2 + clearance, drill / 2 + hole_clearance) -
  clearance`), with `edge_safe` also both ends of a grid step between unclaimed cells
  that passes closer. The claims are on every level of the piece's layers. A via also
  claims each no-via plane (legacy: the `r_via_space` disc around its exact centre;
  class mode: `drill / 2 + hole_to_hole + d / 2` for a plane of via diameter `d`).
- **Centre line.** The cells the centre line passes through (the closed cell squares
  it meets; a via: the cells its centre touches) take the net's own value on the net's
  track levels, over other nets' rings and over its own pads' conflicts: legacy level 0
  (T) only, since W is also the via level; class mode the levels of the net's class
  and its fallback that are not also their via level. The via levels and the no-via
  planes are not overridden, so no via is placed on another net's ring. These cells
  join `padcell[net]`.
- **Permanent.** Fixed copper is never ripped (`rip`, `rebuild`), is not in `routes()`
  or the rip-up log, and survives `snapshot()`, `lock` / `unlock` (the centre lines are
  laid again at each `snapshot()`, so a pad added after a piece does not take its
  cells).
- **Planes.** A piece of another net cuts a plane on its layer (a segment `width / 2 +`
  the plane's pad clearance; a via `max(dia / 2 + clearance, antipad)`, class mode at
  least `drill / 2 + hole_clearance`). A piece that splits a plane is laid with a
  `plane_split` warning (`what`: `add_fixed_segment` / `add_fixed_via`).
- **Join.** A path that ends on a centre-line cell gets one straight stub from the
  cell's centre to the exact projection of that centre on the piece's centre line
  (none if the centre lies on it), as a pad's stub goes to its centre. A pad's own
  `padcell` entry wins where both exist.
- **`cluster(net, items)`.** Items are pad entries `(cx, cy, layers, cells, label,
  ...)` and fixed piece ids of `net`. Pieces that touch (their copper overlaps on a
  shared layer) and the pads they touch (on a shared layer: a pad cell is a centre-line
  cell of the piece, or the pad's centre or a pad cell's centre lies on its copper) are
  one group; pads are joined only through pieces. A group is returned as its first
  pad's entry (its type, label and fields after the label kept) with the layers and
  cells of the whole group; a group of pieces only as `(cx, cy, layers, cells, "fixed
  <id>")`, the middle of its first piece; a pad that touches nothing as it was. A pad
  known only by its centre and usable cells may be missed when a piece ends on a part
  of it with no usable cell.
- **Reading.** `r.fixed` lists the pieces by id: `(kind, net, layer, x0, y0, x1, y1,
  width, drill)` (`kind` `"segment"` with `drill` `None`, or `"via"` with `layer`
  `None` and `x1, y1 = x0, y0`); `r.fixed_cells(id)` the centre-line cells
  `[(layer, idx)]`.

Without fixed copper nothing here runs: no search, commit or snapshot does any new
work. **Tracing:** a `FIXD` chunk per piece, format 2.0 only (`docs/TRACE_FORMAT.md`
section 18.15).

### Reservations and `block_vias`

A **reservation** keeps room free for one net before it is routed: a
corridor, a fan-out, a via site. Other nets do not route through it, a rip-up
never crosses it, and the net itself routes through it as through its own copper.

```python
rid = r.reserve(net, cells=[(layer, idx), ...])            # a corridor along these cells
rid = r.reserve(net, area=(x0, y0, x1, y1), layers=(0,))   # a rectangle, mm
r.release(rid)                                             # end it
r.release_net(net)                                         # end all of a net's; returns their ids
r.reservations                                             # {rid: (net, "active" or "used")}
```

- **`reserve(net, cells=None, area=None, layers=None, wide=False, power=0, cls=None,
  anchors=None)`.** Give exactly one of `cells` and `area` (`ValueError` otherwise).
  `cells`: around each cell, on every level of its layer, what a commit of the net
  through that cell would claim: the track radii (legacy: `r_track`, `r_wide` with
  `wide`; class mode: the radii of class `cls`, default the net's class), plus `power`
  cells. A layer change is not reserved; lay a planned via with `add_fixed_via`.
  `area`: on each router layer of `layers` (default every layer), every level, the
  cells `claim_rect` claims for that rectangle with no margin; `wide`, `power` and
  `cls` are refused. Returns the reservation's id: 1, 2, ... in order, never reused.
  `reservation(rid)` returns a copy of its record (cells, radii, area, cell box,
  anchors, state).
- **While active,** each reserved cell holds `net` on its level, folded with
  everything else there by the claim rule (a cell another net or `BLOCK` also holds
  is `BLOCK`), in the live grids and in `hardT` / `hardW` alike: a pinned owner, as a
  locked net is. So no other net's search enters it, a relaxed search does not cross
  it and `route_net` never rips it. A pad that cannot be reached because of one fails
  with a `no_path` reason that names the reservations of other nets.
- **Use.** `anchors` (default: the first and last of `cells`; for an area, none) are
  cells. When every anchor lies on paths the net has committed (`commit`, `route_net`,
  `drop_to_plane`), the reservation is **used**: after `snapshot()` it then holds
  nothing, so the cells the net did not take are free to every net, while a relaxed
  search of another net still does not enter a cell of it that the net's copper holds
  (ripping the net would only bring the reservation back). Before `snapshot()` a used
  reservation ends instead (that copper is permanent). A reservation with no anchors
  is never used; `release` ends it.
- **Restore.** `rip(net)` (and so `rebuild` and a rip-up) makes the net's used
  reservations active again and empties what its anchors had reached.
- **`release(rid)`** ends a reservation, active or used: its cells hold again exactly
  what they hold on a router that never reserved them, also after commits, permanent
  claims, fixed copper, plane drops, locks and `snapshot()` made in between
  (`tests/test_lock_reserve.py`). An unknown id raises `ValueError`.
- **`snapshot()`** ends the used reservations and keeps the active ones (they are not
  made permanent); an active one no longer needs the anchors its net reached.
- **Not copper.** A reservation is not in `routes()`, `log`, `owners()` or
  `owned_count()`, and it cuts no plane.
- **Direct grid writes** on a reserved cell are not supported, as for a locked net:
  `snapshot()` recomputes such a cell from the claims and warns (`"direct_write"`,
  payload key `"reservations"`). A direct write made before a reservation on a cell
  it later covers is lost when it is released, without a warning.

**`block_vias(x0, y0, x1, y1, net=None)`** keeps vias of every net, its own too, out
of a rectangle (mm): it sets the cells `block_rect` sets on `novia`, on every no-via
plane (legacy: `novia`; class mode: each plane), and leaves the value grids alone.
With `net=None` it is permanent. With a net it is claimed for that net, as a via's
no-via disc is: after `snapshot()` `rip(net)` removes it, before it is permanent. A
locked net raises `RouterError`; a rectangle with no cell on the grid raises
`ValueError`. Returns the cell box `(i0, j0, i1, j1)`. Use it instead of writing
`novia` directly.

**How it works.** The C core keeps reservations in the base model of the locks: while
any net is locked or any reservation exists it keeps the base grids (the permanent
claims only), and each cell's permanent value is the base folded with its pinned
owners (locked nets and active reservations), its live value that folded with every
other owner. A reservation is an owner of its cells in the ownership lists, so
`reserve`, a change of state and `release` recompute only its cells. A relaxed search
checks the relax ban per cell only while a used reservation exists. Without
reservations nothing here runs: no search, commit or snapshot does any new work.

**Tracing.** Format 2.0 only: an `RSRV` chunk per `reserve` (and per live reservation
at `attach`), an `RLSE` per reservation released and a `BVIA` per `block_vias`
(`docs/TRACE_FORMAT.md` sections 18.16 and 18.17). The changes of state are derived
from the `CMIT`, `RIP ` and `SNAP` chunks. A format-1.0 recorder refuses them.

### Escape planner

`gridrouter/escape.py` (optional, pure Python) plans how each signal pin of a
fine-pitch part (a QFN, a TSSOP side) leaves its pad row, before the board is routed,
and lays the plan with the calls above. A router that does not use it does no new work.

```python
from gridrouter import escape
part = escape.Part("U2", pads=[escape.EscPad("1", net, (x, y), (0.2, 0.6)), ...],
                   body=(x0, y0, x1, y1), exposed=[escape.EscPad("49", gnd, (cx, cy), (3.6, 3.6))],
                   exposed_nets=(gnd,), series={"20": escape.EscPad("1", net20, (x, y), (0.5, 0.6), ref="R20")},
                   names={net: "name"}, no_via=(...), plane_nets=(gnd, p3v3))
plan = escape.plan(r, part)          # reads the router; changes nothing
print(plan.text())                   # one line per pin; plan.report() as plain data
plan.apply(r, mode="reserve")        # or mode="commit"
```

**Input (`Part`).** The part's reference; its signal pads (`EscPad`: pin, net, centre,
size as placed, shape, router layers, no-connect flag) and rotation (a multiple of 90
degrees); the body outline and whether vias may sit on it (`vias_under_body`, default
no); the exposed pad's pieces and the nets that may join it; the series part of each
pin (`series`: the pad of a resistor or capacitor of the pin's net); the classes
(`classes`, or the router's class table, which
`escape.classes_from_router(router, nets)` gives); `fine_pitch` (the caller
names the part fine-pitch); net names; the nets that may have no via
(`no_via`) and the plane nets; pins already joined by existing copper (`done`); other
parts' pads and existing copper near it (`others`, `copper`), which the exact checks
use; `rules` (default the router's class rules); `reach`, how far beyond the pad row
it looks (mm, default 1.2). All coordinates are mm on the router's grid.

**Fine-pitch test.** The part is planned when its pitch (the smallest centre spacing
of neighbours on a side) is below `2 * (track + clearance)` of a pin's class, or when
the caller names it. Pins with no net, no-connect pins and `done` pins are skipped
(reported as `skipped` / `existing`).

**Fixed choices first,** in this order: a pin of an exposed-pad net straight inwards
into the exposed pad; a pin joined along the row to a same-net neighbour; a straight
run on the pin's axis into its series part (if the part's pad lies across the axis).
Each is checked exactly (mm) and on the grid.

**Via sites.** `plan(router, part, max_options=40)` keeps at most `max_options` sites
per pin. Rows of candidate sites outside the pad row (every 0.1 mm out to
`reach`, the lateral offset up to the row's depth, so neighbouring pins' rows are
staggered), each on a grid cell, each reached by an octilinear stub (out of the pad,
then a 45-degree leg, or the other way round). A site is kept only if the via passes
the **exact** check (clearances to every pad and to the copper given, the pad no-via
zone `max(dia / 2, drill / 2 + hole_clearance)`, `via_pad_dist`, the hole rules, the
body) **and** the router's own `via_ok` for the net's via size, and its stub passes the
exact check and is free on the net's track level. A site that passes the exact check
but not the grid (a claim the input does not show) is rejected with that cell's owner
as the cause. An order-preserving dynamic programme per side then gives the pins their
sites: the most pins escaped, then the shortest stubs, the escapes' lateral positions
increasing along the row, every two consecutive ones compatible (exact clearances
via-via with the hole rules, via-track, track-track, and on the grid: neither's stub
under the other's via claims or reserved corridor). A pin may then carry on on any
other route layer, or on a links layer whose area holds the via (`exits`). A pin whose
net may have no via, or whose series part is not straight ahead, gets a **lane**: a
straight run out of the row, as far as it is free; `route_net` carries on from it.
Series parts are kept in pin order per side: a pin whose series part breaks the order
(outside a longest order-keeping subsequence) loses its straight run and lane;
`plan.crossings` counts the crossing pairs per side.

**Plane check.** Every chosen via, side by side in the programme's order, is checked
with the plane what-if check (`rt_plane_split`) on every plane of another net (links
layers, and `"none"` layers with a `plane_net`), together with the vias accepted
before it (`rt_plane_split`'s base). It is checked twice, once with the exact cuts of
fixed vias (what `apply(mode="reserve")` lays) and once with the discs of router vias
(what `"commit"` lays). Tested together, a disc that takes a small piece away can hide
the split the exact cut makes. A site that would split a plane (its raw piece count,
or its count at any level of the neck test) is dropped for the pin's next site; when
every site left would, the pin is refused.

**Report.** `plan.pins[pin]` is a `PinPlan`: `kind` (`"exposed_pad"`, `"joined"`,
`"series"`, `"lane"`, `"via"`, `"existing"`, `"skipped"` or `"refused"`), the path
(mm, from the pin's centre), the via and its size, the grid cells, `exits`, the
target or joined pin and, for a refused pin, `reason`, one of

- `no via site in reach` (no candidate is clear of the part's own pads, body, the
  edge and the no-via zones, or the sites are taken by the escapes of named pins);
- `blocked by <part>` or `blocked by net <name>` (another part's pad, existing copper,
  or a grid cell held by a net, named by the part whose pad of that net is nearest);
- `series part out of order`;
- `would split <layer> (<net>)`,

with `detail` and `audit`: every candidate and its cause, so a caller can re-measure
the refusal itself (`tests/test_escape.py` and KA-2 do). `plan.counts()`,
`plan.report()` and `plan.text()` summarise it.

**`plan.apply(router, mode)`.** `"reserve"`: each planned via is laid with
`add_fixed_via`, so `route_net` only has to reach it, and its stub (and each lane) is
kept free with `reserve(cells=..., anchors=[the via's or the lane end's cell])`; the
fixed choices and the whole escape of a plane net (nothing routes a plane net's pins)
are laid with `add_fixed_segment`. `plan.pieces_of(net)` gives the fixed pieces to
pass to `cluster()`. `"commit"`: every escape is committed as copper (`commit`, a via
escape with `end_via`). A plan is applied once, to the router it was made on
(`ValueError` otherwise). Both modes use only recorded calls, so a recorded run
replays.

**Order of a run.** plan, then apply (reserve), then the board's fixed copper, then the
plane drops, then `snapshot()`, then route. The planner reads the grids as they are
when it runs; it checks the fixed copper exactly from `Part.copper`, so that copper
need not be laid first.

**Determinism.** The plan depends only on its input and the router's grids: no
iteration over sets or dicts of strings (`tests/test_escape.py` runs it with two
`PYTHONHASHSEED` values).

**Limits.** Pads are taken as their boxes (a round or rounded pad as its rectangle,
which is conservative). One part per call; parts planned one after another see each
other through the grid only. A pin's escape is on its pad's first layer.

### Reports and warnings

The router says why a pad failed, what it laid thinner than asked and what went
wrong while routing. Reports are always on and only add attributes: `failed`,
`log`, `rips` and every return value are unchanged, and no extra search is run.

- `failures`: `{(name, label): (reason, detail)}` for each pad `route_net` or
  `drop_to_plane` added to `failed`. `route_net(name)` first drops `name`'s
  entries, as it does in `failed`. `reason` is one of:
  - `target_blocked`: no cell of the pad can be entered. `detail` names what
    holds them: `net 3` (claimed since `snapshot()`), `edge`, `pad`,
    `pad (net 4)`, `net 5 (permanent)` or `permanent`; or `no pad cells`,
    with what holds the pad centre.
  - `no_path`: the search found nothing at the requested width, nor at the
    thin fallback width if one was tried (and not through other nets' copper,
    if rip-up was tried).
  - `search_limit`: `drop_to_plane`'s search stopped at `max_cost`.
  - `rips_skipped`: the rip-up attempts were skipped: no `snapshot()` yet,
    `rips` had reached `max_rips`, or the net had used up its own
    rip budget (`set_net(net, max_rips=N)`, see
    [Per-net settings](#per-net-settings)): `detail`
    then starts `net rip budget used up (n of N)`.
  - `rip_failed`: the path was still not free after the rip-up; `detail`
    names what still holds it (for example copper laid outside `route_net`).
  - `no_via`: `drop_to_plane` on a net set `no_via`; nothing was
    searched.
  - `link_too_long`, `link_split`, `via_split`: the last path found
    for the pad was refused: a run on a links layer longer than its
    `link_max`, a run that would split a plane, or a via that would split a
    plane (see [Links layers and planes](#links-layers-and-planes)). `detail`
    says which and, for `route_net`, ends with `; then no path with the links
    layers masked out` when the last search ran without them.

  A locked net's copper is never crossed by the rip-up search: a pad that
  could only be reached through it gives `no_path`, and `detail` then ends
  with `(locked nets are never crossed: net 5)`; a pad whose cells it holds
  gives `target_blocked` with `net 5 (locked)`. Reserved cells of other nets
  are not crossed either: after a relaxed search, the `no_path` detail ends
  with `(reserved cells are never crossed: reservation 1 of net 4, ...)`. Both
  lists name every locked net and every reservation of another net, not only
  the ones in the way.

  A `no_via` search (see [Per-net settings](#per-net-settings))
  that cannot reach a pad without changing layer gives `no_path` (or
  `rips_skipped`), with `no_via: the net may not change layer` in `detail`.
  In class mode the `no_path` detail names the class and width:
  `no path at class Power width 0.5 mm` (and `or at the fallback class Default
  width 0.2 mm` when the net may fall back).

  `detail` is plain text.
- `failure_reasons()`: `[(reason, detail)]`, one per entry of `failed`, in
  the same order. An entry the router did not record (one the caller added,
  such as the dongle's `("time budget", name, queue)`, or whose label the
  caller rewrote) gives `("caller", "")`.
- `fallbacks`: `[(name, label, from_wide, to_wide)]`, appended each time a
  path is committed thinner than asked (`route_net`'s thin attempts with
  `wide=True`, `drop_to_plane`'s thin fallback). It is a log: a net routed
  again may appear again. In class mode the entries are
  `(name, label, from_class, to_class)`, class names (see
  [Net classes and levels](#net-classes-and-levels)).
- `novia_planes`, `hard_novia_planes`: the no-via planes, live and
  permanent, one per via size in class mode (`novia_planes[0]` is `novia`);
  `[novia]` and `[hard_novia]` otherwise.
- `warnings`: `[(kind, payload)]` of every warning, in order. The kinds:
  - `"rip_budget"`: `route_net`'s own rip-up made `rips` reach `max_rips`
    (not a caller setting `rips`). Its payload is `{"name", "rips",
    "max_rips", "queue_remaining"}`.
  - `"net_rip_budget"`: `route_net`'s own rip-up made the net's own
    rip count reach its budget (`set_net(net, max_rips=N)`). Payload
    `{"name", "net", "rips", "max_rips", "queue_remaining"}`: the call's name,
    the net, its count and its budget. A budget of 0 is never reached by a
    rip-up, so it gives no warning (its pads still say why they failed).
  - `"rip_cycle"`: rip-up goes round in a cycle, such as net A rips
    B, B (routed again) rips A, A rips B again, or a longer ring over the same
    nets. Payload `{"nets", "names", "area", "name", "rips"}`: the nets of the
    cycle (ascending) and their `route_net` names, `area` = `(x0, y0, x1, y1)`
    in router mm (cell centres, `x = i * cell`), the box of the path cells
    where the cycle's rip-ups crossed the other nets' copper, the name of the
    `route_net` call that found it and `rips` then (as the caller left it: a
    caller that resets `rips` itself sees small numbers here); `area` is
    `None` if no contested cell was found. It is a report only: it
    changes no route, and routing goes on. See
    [Rip-cycle detection](#rip-cycle-detection).
  - `"direct_write"`: `snapshot()` found cells of locked nets or
    reservations whose values their claims do not give, because a direct grid
    write landed there (not supported; see [Locked nets](#locked-nets)
    and [Reservations and `block_vias`](#reservations-and-block_vias)). Its payload
    is `{"cells", "nets"}`: how many (grid, cell) pairs, and the locked nets;
    with reservations also `"reservations"`, the ids of the live ones.
  - `"plane_split"`: a caller's `commit` or `add_via` laid copper
    that splits a plane of another net (it is laid anyway). Payload
    `{"what", "net", "layer", "plane_net", "raw", "eroded"}`: the call, the
    net, the plane's layer name and net, and the piece counts `(before, after)`
    raw and at the neck test (the most pieces at any level).
  - `"plane_baseline"`: at the first `route_net` or `drop_to_plane`,
    a plane is already in more than one piece. Payload `{"layer", "net",
    "raw", "eroded", "min_neck"}`.
- `queue_remaining` (default `None`): set by the caller to a number, or to a
  function of no arguments that returns one, read when a warning is given.
- `on_warning(kind, payload)`: called with each warning after it is appended
  to `warnings`. The default gives it to `warnings.warn` with the category
  `gridrouter.GridrouterWarning`, so it shows on stderr when it happens.
  Assign `r.on_warning = f` to replace it.

#### Rip-cycle detection

`route_net` reports rip-up that goes round in circles with a
`"rip_cycle"` warning (above). It is always on and
is a report only: it reads the grids and its own history, and changes no
route, no rip and no failure. It runs only on a rip-up, so a run with no
rip-up pays nothing for it.

- **History.** Each rip-up of `route_net(net, name, ...)` adds the edges
  `net -> v` for each net `v` it ripped (its victims), with the box of the
  path cells that other nets' copper held (on the level the relaxed search
  ran on). The detector keeps the last 64 rip-ups since `snapshot()`
  (`snapshot()` clears it); older ones leave it.
- **Cycle.** A new edge `net -> v` closes a cycle when the history has a
  chain of edges from `v` back to `net` (the shortest, found breadth-first in
  ascending net order). The cycle is the set of nets on that ring.
- **Report.** When the same set of nets closes for the second time (for
  example A rips B, B rips A, A rips B again; or A rips B, B rips C, C rips
  A, A rips B again), one warning is given, with the nets, their names, the
  box in mm of the boxes of the ring's edges (each edge's latest rip-up) and
  the call, unless every net of the set was named by an earlier `rip_cycle`
  warning since the snapshot. So each set is reported at most once, however
  often it goes round, and a board where rip-up thrashes over many nets gives
  one warning per net it brings in, not one per ring: a run gives at most one
  warning fewer than it has ripping nets. (On the KA-4 board, 600 rip-ups
  over 22 nets: 17 warnings; reporting every distinct set would give 89.)
- It is deterministic: no timing, no hash order.

A cycle does not stop rip-up: the router's `max_rips` and the per-net
budgets (`set_net(net, max_rips=N)`) do that.

## API reference

**Every newer behaviour is off by default.** `Router(nx, ny, cell)` with none of
the newer arguments, and no call of a newer method, routes exactly as
`tests/ref_router.py` does (the same paths, costs, grids and rip-ups) and as fast
as before. Each feature runs only when you use it: `layers=` or `layer_cost=`,
`classes=`, a links layer or a `plane_net`, `set_net`, `lock`,
`add_fixed_segment` / `add_fixed_via`, `reserve` / `block_vias`, and
`gridrouter.escape`. The reports are always on and change no result; the
warnings among them go to `on_warning`, which by default shows them on stderr.
Tracing is off unless you use `TracedRouter`, and a `Recorder` writes format 1.0
unless you ask for 2.0. In the tables below, **new** marks what the reference
router does not have.

```python
import gridrouter
r = gridrouter.Router(nx, ny, cell=0.1, strict=False, ...)
```

### Constructor

| Parameter | Default | Meaning (reference name) |
|---|---|---|
| `nx`, `ny` | required | grid size in cells (`NX`, `NY`) |
| `cell` | 0.1 | cell pitch in mm (`G`) |
| `strict` | False | True: 4 directions, wrong-way 3.0, diagonal 1.0, heuristic 10*(dx+dy). False: 8 directions, wrong-way 1.6, diagonal 1.2, octile heuristic (`STRICT`) |
| `dirs` | from `strict` | `[(dx, dy, base cost)]` (`DIRS`) |
| `wrong_way`, `diagonal` | from `strict` | multipliers used to build `step` (`WRONG_WAY`, `DIAGONAL`) |
| `step` | built | `[[cost per dir] for each layer]`; layer 0 prefers x, layer 1 prefers y; with `layers=`, each layer's `dir` (`STEP`) |
| `bend_45`, `bend_90` | 12, 40 | used to build `turn` (`BEND_45`, `BEND_90`) |
| `turn` | built | `(len(dirs)+1) x len(dirs)` table, `None` = forbidden; the last row is a path start or the cell after a via (`TURN`) |
| `via_cost` | 250 | (`VIA_COST`); also the base that a net's own via cost replaces (see [Per-net settings](#per-net-settings)) |
| `rip_cost`, `max_rips` | 150, 400 | (`RIP_COST`, `MAX_RIPS`) |
| `heuristic` | from `strict` | `(a, b, c)`: h = max(0, a*max(dx,dy) + b*min(dx,dy) - c); strict (10, 10, 30), else (10, 4, 30) |
| `track`, `track_wide` | 0.20, 0.50 | widths written to segments (`TRACK`, `TRACK_PWR`) |
| `r_track`, `r_wide` | (3, 5), (5, 7) | T / W claim radii in cells for a thin / wide track (hard-coded in `commit`) |
| `r_via`, `r_via_space` | (5, 7), 8 | via claim radii; radius of the `novia` disc (hard-coded in `add_via`) |
| `pad_clear` | (0.30, 0.50) | T / W pad clearance in mm, plus `cell * power` (hard-coded in `add_pad`) |
| `pad_novia` | 0.6/2 + 0.1 | `novia` margin around pads in mm (`VIA_DIA / 2 + 0.1`) |
| `edge_margin` | (0.3+0.15, 0.3+0.35) | T / W keep-out from the grid border in mm (`RULES["edge"] + ...`); `None` disables it |
| `layers` | `None` | **new**: a list of 2 to 8 layer dicts, top to bottom; `None` is the 2-layer router of before. See [Layers](#layers) |
| `layer_cost` | `None` | **new**: the cost of a via from layer to layer: a number, an `nl` x `nl` matrix or `{"per_layer": [...]}`. `None`: `via_cost` everywhere. See [Layers](#layers) |
| `classes` | `None` | **new**: a class table `{name: {"track", "clearance", "via_dia", "drill", "fallback"}}` in mm. Given, the router is in class mode: the table sets the levels, radii and margins, and `track` ... `edge_margin` above are not used. See [Net classes and levels](#net-classes-and-levels) |
| `rules` | `None` | **new**, class mode only: `{"hole_clearance", "hole_to_hole", "via_pad_dist", "edge_clearance", "pad_clearance"}` in mm; missing keys take their defaults |
| `merge_levels` | `False` | **new**, class mode only: one level for every via size and the widest track, as the 2-level router has |
| `edge_safe` | `True` in class mode | **new**, class mode only: raise each radius until no grid step between two free cells passes closer than the clearance |
| `link_retries` | 4 | **new**, a router with links layers or planes: how many times `route_net` searches a pad again after a refused link or via, before one last search with the links layers masked out. See [Links layers and planes](#links-layers-and-planes) |

`Router.for_board(width_mm, height_mm, cell=0.1, **kw)` sizes the grid the way
gen_pcb.py does: `round(w / cell) + 1` cells.

### Attributes

- `NX`, `NY`, `NC`, `G`, `BLOCK`, `START`, `DIRS`, `STEP`, `TURN`, `VIA_COST`,
  `RIP_COST`, `MAX_RIPS`, `TRACK`, `TRACK_PWR`: the constants in use.
- `T[layer][idx]`, `W[layer][idx]`, `novia[idx]`: live views of the C grids
  (ctypes arrays). They can be read anywhere. Writing is supported before
  `snapshot()`, as gen_pcb.py does for `BUCK_AREA`. `T` and `W` are lists with
  one view per layer (`NL` of them).
- `hardT`, `hardW`, `hard_novia`: the permanent grids: those of the last
  `snapshot()`, with the permanent claims made since, the claims of locked
  nets (see [Locked nets](#locked-nets)) and the active
  reservations (see [Reservations and `block_vias`](#reservations-and-block_vias)).
- `locked` (**new**): the locked nets, a sorted tuple.
- `NL`, `layer_names`, `layer_modes`, `layer_cost` (**new**): the number of
  layers, their names (default `["F.Cu", "B.Cu"]`), their modes (`"route"`,
  `"links"` or `"none"`) and the `NL` x `NL` via cost table. For the default
  router these are 2, `["F.Cu", "B.Cu"]`, `["route", "route"]` and `via_cost`
  in every entry.
- `edges`, `stubs`, `vias`, `padcell`, `width`, `failed`, `log`, `rips`: same
  meaning and structure as in the reference.
- `ewidth`: a property returning a copy of the reference's
  `{(net, layer, edge): width}` dict.
- `last_cost`, `last_expanded`: cost and expanded-state count of the last search.
- `last_status` (**new**): how the last search ended: 1 found a path, 0
  exhausted (every reachable state expanded), 2 stopped at `max_cost`; `None`
  before the first search and after one that raised.
- `skip_joined_stubs` (**new**, default `False`): when `True`, `commit` adds no
  pad stub at a path end that lands on a grid edge this net already owns on
  that layer. Such a stub would only double the connection to the pad centre.
  The dongle sets it to `True`. It changes the output, so it is off by default
  to keep the oracle results. Tested in `tests/test_api.py`.
- The reports, `failures`, `failure_reasons()`, `fallbacks`, `warnings`,
  `queue_remaining` and `on_warning`, and the no-via planes `novia_planes` and
  `hard_novia_planes`: see [Reports and warnings](#reports-and-warnings).
- `links`, `cut_planes`: see [Links layers and planes](#links-layers-and-planes);
  `fixed`: see [Fixed copper](#fixed-copper); `reservations`: see
  [Reservations and `block_vias`](#reservations-and-block_vias).

### Methods

Same names and arguments as the reference unless marked **new**.

| Method | Notes |
|---|---|
| `claim_rect(net, layers, x0, y0, x1, y1, d_t, d_w)` | permanent claim of a rectangle in mm grown by d_t / d_w |
| `claim_disc(net, layer, i, j, r_t, r_w)` | |
| `block_rect(x0, y0, x1, y1)` | BLOCK on every layer and `novia` |
| `block_cells(layer, i0, j0, i1, j1, levels=(0, 1))` | **new**: BLOCK a cell rectangle (inclusive), same as writing `T`/`W` directly but also correct after `snapshot()` |
| `add_pad(net, layers, cx, cy, x0, y0, x1, y1, power, allow_vias=False)` | `allow_vias` is **new**: no no-via zone around this pad ([Net classes and levels](#net-classes-and-levels)) |
| `via_ok(idx, net)` | class mode: the net's class's via level and plane |
| `snapshot()` | everything so far becomes permanent; clears `log`, `rips`, and `locked` (a locked net becomes permanent) |
| `rebuild(drop)` | removes the nets named in `drop` (keys of `log`); incremental, see below. **New:** skips the names of locked nets and returns them (`[]` if none) |
| `rip(net)` | **new**: remove one net number's post-snapshot claims and bookkeeping; a locked net raises `RouterError` |
| `lock(net)`, `unlock(net)`, `locked` | **new**: locked nets ([Locked nets](#locked-nets)) |
| `reserve(net, cells=None, area=None, layers=None, wide=False, power=0, cls=None, anchors=None)`, `release(rid)`, `release_net(net)`, `reservations`, `reservation(rid)`, `block_vias(x0, y0, x1, y1, net=None)` | **new**: [Reservations and `block_vias`](#reservations-and-block_vias) |
| `owners(level, path)` | **new**, replaces the reference's `own` dict: set of nets whose post-snapshot claims cover the path cells on level 0 (T) / 1 (W) |
| `path_free(level, path, net)` | **new**: every path cell on that level is 0 or `net` |
| `search(net, sources, targets, wide, goal=None, max_cost=None, via_goal=False, relax=False, no_via=None, via_cost=None, cls=None)` | returns `(path or None, new_via)`; sources / targets may also be `array.array("i")` from `encode()`; `no_via`, `via_cost` are **new** ([Per-net settings](#per-net-settings)); `cls` is **new**, class mode only |
| `encode(cells)` | **new**: `[(layer, idx)]` to an encoded array (`layer * NC + idx`) |
| `commit(net, path, wide, power, end_via=False, cls=None)` | `cls` is **new**, class mode only (`ValueError` otherwise) |
| `add_via(net, i, j, power, cls=None)` | `cls` is **new**, class mode only |
| `route_net(net, name, pads, wide, power, no_via=None, via_cost=None)` | returns the ripped net names; `no_via`, `via_cost` are **new** |
| `drop_to_plane(net, name, pad, joined, max_cost=600)` | `max_cost` is **new** (was the literal 600); a `no_via` net fails with reason `no_via` |
| `set_net(net, no_via=None, via_cost=None, cls=None, allow_fallback=None, use_links=None, max_rips=None)`, `net_settings(net)` | **new**: per-net settings ([Per-net settings](#per-net-settings)); `cls` and `allow_fallback` in class mode only ([Net classes and levels](#net-classes-and-levels)); `use_links` with links layers only ([Links layers and planes](#links-layers-and-planes)); `max_rips` any router |
| `links`, `plane_pieces()`, `cut_planes` | **new**: [Links layers and planes](#links-layers-and-planes) |
| `add_fixed_segment(net, layer, x0, y0, x1, y1, width)`, `add_fixed_via(net, x, y, dia, drill)`, `fixed`, `fixed_cells(piece)`, `cluster(net, items)` | **new**: [Fixed copper](#fixed-copper) |
| `routes(sizes=False)` | **new**, replaces `emit`: `(segments, vias)`. `segments = [(layer, x0, y0, x1, y1, width, net)]` and `vias = [(x, y, net)]`, in mm from cell (0, 0). Collinear edges are merged and spurs dropped, as `emit` did. `sizes=True`: `vias = [(x, y, net, via_dia, drill)]` |
| `owned_count(net)`, `search_stats()` | diagnostics |

### Module-level names

- `BLOCK`, `RouterError` (raised on bad cells, cost overflow, or relax before
  snapshot).
- `GridrouterWarning` (**new**): a `UserWarning` subclass, the category of the
  default `on_warning`.
- `build(force=False, quiet=True)`: compiles the library if it is missing or
  older than the C source (always with `force`), and returns its path; with
  `quiet=False` it prints the compiler's warnings. `Router()` calls it on
  first use.
- `make_dirs(strict)`, `make_step(dirs, wrong_way, diagonal, prefer=("x", "y"))`,
  `make_turn(dirs, bend_45, bend_90)`, `disc(r)`: the reference's table code;
  `prefer` is **new** (see [Layers](#layers)).
- `default_layer_names(nl)` (**new**): `["F.Cu", "In1.Cu", ..., "B.Cu"]`.
- `cell_mask(shape, nx, ny, cell)` (**new**): the cells (bytes of `nx * ny`, 1
  inside) whose centres lie inside a shape, as the links layers' `areas` and
  `outline` read it (see [Links layers and planes](#links-layers-and-planes)).
- `class_table(classes, rules=None, cell=0.1, edge_safe=True, merge_levels=False)`,
  `clearance_radius(s, cell, edge_safe=False)`, `RULE_DEFAULTS` (**new**): see
  [Net classes and levels](#net-classes-and-levels).
- `LINK_DEFAULTS` (**new**): the defaults of the `link_max`, `min_neck`,
  `clearance` and `antipad` layer keys; `neck_levels(min_neck, cell, discs=(),
  slack=0.0)` (**new**): the levels `(lo2, hi2)` of a plane's neck test (see
  [The neck test](#the-neck-test)).
- `fixed_cells(a, b, dists, gn, nx, ny, edge_safe=False)` and
  `centre_cells(a, b, gn, nx, ny)` (**new**): the cells a fixed piece from `a`
  to `b` claims at each distance, and its centre-line cells, all in integer
  nanometres (see [Fixed copper](#fixed-copper)). Not the method
  `Router.fixed_cells(piece)`.
- `gridrouter.escape` (**new**, imported on its own): `Part`, `EscPad`,
  `Copper`, `plan`, `Plan`, `PinPlan` and `classes_from_router` (see
  [Escape planner](#escape-planner)).
- `gridrouter.kicad.emit(board, router, netinfo, names, pcbnew, origin=(0, 0), via_dia=0.6, via_drill=0.3, layers=None)`:
  adds `PCB_TRACK` / `PCB_VIA` objects exactly as the reference `emit` did.
  It returns `(n_segments, n_vias)`. `layers` gives the KiCad layer id of
  each router layer. Without it, the default 2-layer router goes to
  `pcbnew.F_Cu` and `pcbnew.B_Cu` as before, and any other router is mapped
  by its `layer_names` with `gridrouter.kicad.layer_ids(board, router, pcbnew)`.
  That looks each name up on the board (KiCad 10 renumbered its copper
  layers, so ids are never computed) and raises `ValueError`, adding nothing,
  if the board has fewer copper layers than the router or a name is not one
  of its copper layers. Vias are through vias from the first router layer's
  KiCad layer to the last one's, of the size `routes(sizes=True)` gives (a
  class router), else `via_dia` / `via_drill`.

### C functions

These are not part of the Python API but are worth knowing.

- `rt_last_status(r)` returns how the last `rt_search` ended (`RT_S_FOUND` 1,
  `RT_S_EXHAUSTED` 0, `RT_S_MAX_COST` 2). `search` reads it only after a
  search with `max_cost` that found nothing; otherwise `last_status` follows
  from the result.

- `rt_set_via_base(r, base)` stores the base via cost that a query's own
  `via_cost` replaces in `rt_search_ml` (`max(0, via_cost + layer_cost[l][m]
  - base)`). `rt_new` sets it to its `via_cost`; `rt_new_ml` to
  `layer_cost[0][1]` until it is called; `Router(layers=...)` calls it with
  its `via_cost` argument.

- `rt_pin(r, net)`, `rt_unpin(r, net)`, `rt_pinned(r, net)`, `rt_has_base(r)`:
  the pinned nets behind `lock` and `unlock`, and whether the base grids exist
  (see [Locked nets](#locked-nets)). `rt_rip` of a pinned net
  returns `RT_ESTATE`; `rt_snapshot` returns the count the `direct_write`
  warning reports.

- `rt_set_novia_planes(r, n)`, `rt_novia_plane(r, s)`, `rt_hard_novia_plane(r, s)`,
  `rt_novia_rect_n(r, s, ...)`, `rt_add_via_nv(r, net, i, j, radii, nvradii)`,
  `rt_via_ok_nv(r, idx, net, via_level, plane)` and `rt_query.via_plane`: the
  no-via planes of class mode (one owner grid per plane, rebuilt on rip;
  `rt_set_novia_planes` before any claim, with `nc * (levels + planes) <=
  UINT32_MAX`). Plane 0 is `novia`; with one plane everything is as before.

- `rt_set_cut_planes(r, n)`, `rt_cut_plane(r, p)`, `rt_hard_cut_plane(r, p)`,
  `rt_set_plane(r, p, outline, lo2, hi2)`, `rt_cut_disc`, `rt_cut_path`,
  `rt_cut_rect`, `rt_plane_split(r, p, idx, rad, n, out)`,
  `rt_set_links_area(r, layer, area, r2)`, `rt_links_mask(r, layer, seed, n,
  out)` and `rt_query`'s `links_mask`, `seed` and `vban`: the planes and links
  layers ([Links layers and planes](#links-layers-and-planes)). The cut planes
  are owner planes after the no-via planes, so `rt_set_cut_planes` comes after
  `rt_set_novia_planes` and before any claim.

- `rt_claim_cells(r, net, g, idx, n)` and `rt_set_cells(r, net, g, idx, n)`:
  fixed copper. `rt_claim_cells` claims a list of cells of grid `g` (a value grid,
  a no-via plane or a cut plane) permanently, as `rt_claim_disc` does a disc;
  `rt_set_cells` writes `net` into the base (pinned nets) or hard grid of value
  grid `g` at the cells and recomputes their values (the centre-line override).

- `rt_reserve(r, net)`, `rt_res_path(r, rid, cells, n, radii)`, `rt_res_rect(r, rid,
  layer, i0, j0, i1, j1)`, `rt_res_cells(r, rid, g, idx, n)`, `rt_res_set(r, rid,
  state)`, `rt_res_state`, `rt_res_count`, `rt_release(r, rid)`, `rt_res_at(r, g,
  idx)` and `rt_block_vias(r, net, s, i0, j0, i1, j1)`: reservations and
  `block_vias` ([Reservations and `block_vias`](#reservations-and-block_vias)). A
  reservation is an owner `-rid` in the ownership lists; `rt_owners` skips it.

- `rt_novia_rect(r, i0, j0, i1, j1)` marks every cell of an inclusive cell
  rectangle as "no via" permanently (clipped to the grid). `add_pad` and
  `block_rect` use it for their `novia` margins, instead of a Python loop over
  cells. It has no unit test of its own: the oracle tests call `add_pad` and
  `block_rect` and compare the `novia` grids with the reference, and
  `test_search_ml.py` calls it directly to build its scenes.

## Tracing

A trace is a file (`.grtrace`) that records one routing run: the router's
settings, every search with its A* wavefront (the cells it expanded, in
order, with their costs), every commit, via and rip-up, and, if you add it,
the KiCad board. Use it to see afterwards why a net failed, where a search
spent its time, or what a rip-up removed. The viewer in `viewer/` replays a
trace (see [viewer/README.md](viewer/README.md)). The file format is
[docs/TRACE_FORMAT.md](docs/TRACE_FORMAT.md).

Tracing is off unless you ask for it. `gridrouter.Router` and the default
library are unchanged: the trace hook in the C core is compiled only with
`-DRT_TRACE`, into a second library that only `TracedRouter` loads.

### Recording a run

```python
from gridrouter.recorder import Recorder, TracedRouter

r = TracedRouter(60, 40, 0.1)               # the same arguments as gridrouter.Router
nx = r.NX
with Recorder("run.grtrace") as rec:
    rec.attach(r, nets={1: "A"})            # settings, grids, net names
    rec.phase("pads")
    r.add_pad(1, (0,), 1.0, 1.0, 0.9, 0.9, 1.1, 1.1, 0)
    r.add_pad(1, (0,), 4.0, 3.0, 3.9, 2.9, 4.1, 3.1, 0)
    r.snapshot()
    rec.phase("routing")
    pads = [(1.0, 1.0, (0,), [(0, 10 * nx + 10)], "A.0"),
            (4.0, 3.0, (0,), [(0, 30 * nx + 40)], "A.1")]
    r.route_net(1, "A", pads, False, 0)
    rec.routes()                            # the result of routes(), for comparison
# leaving the block writes the END chunk and detaches the router
```

- `TracedRouter` is a `Router` subclass. It takes the same arguments and gives
  the same results, with or without a recorder (`tests/test_trace.py` and
  `tests/run_traced.py` check this). Without a recorder attached it does not
  trace. `check=True` asserts the trace invariants after every search; the
  tests use it.
- `Recorder(path, major=1)` writes one file, in trace format 1.0 by default
  (byte for byte as before). Format 1.0 describes only the 2-layer router of
  the reference. A major-1 recorder raises `ValueError`, before anything
  changes or is written, when it is asked to record what 1.0 cannot describe:
  a router with more than 2 layers, a layer mode other than `"route"`, a
  `layer_cost` that differs between the two directions, net classes, links
  layers or planes; a net with a setting of its own, a locked net, fixed copper
  or a reservation; and the calls that would make them (`set_net`, a `search`
  or `route_net` with `no_via` or a via cost of its own, `lock`, `unlock`,
  `add_pad(..., allow_vias=True)`, `add_fixed_segment`, `add_fixed_via`,
  `reserve`, `release`, `release_net`, `block_vias`). The message names the
  reason and says to use `major=2`. The full list is in the specification,
  section 18.7.
- `Recorder(path, major=2)` writes format 2.0 (specification section 18) for
  any router: every layer, the per-layer step rows, `layer_cost`, the layer
  modes and names, each search's query and status, and a chunk for each newer
  call (`NSET`, `LOCK`, `CLSS`, `PLNE`, `FIXD`, `RSRV`, `RLSE`, `BVIA`).
  `gridrouter.recorder.format_major(router)` gives the lowest version that can
  describe a router as it is.
- **The viewer reads format 1 only.** It refuses a 2.0 trace with a plain
  message ("this trace uses format 2.0 (more than two router layers, net
  classes or newer router features), which this viewer does not read yet; it
  reads format 1 traces"). The Python reader (`gridrouter.tracefile`) reads
  both.
- `attach(router, origin=(x, y), nets=...)` starts a session: `origin` is the
  board position of router cell (0, 0) in mm, `nets` maps router net numbers to
  names. Then `phase(text)`, `mark(text)`, `grids(label)`, `routes()`,
  `board(...)` and `close()`. Every chunk is flushed when it is written, so a
  viewer can follow a file that is still growing.
- Calls are recorded at the outermost level only: `add_pad` writes one `PAD `
  chunk, not also the `claim_rect` it makes. The format specification,
  section 5, lists what each method writes.

### The traced library

`gridrouter.recorder.load_traced()` builds and loads the traced library;
`TracedRouter` calls it. It reuses `gridrouter.build()` with `-DRT_TRACE`
added to `GRIDROUTER_CFLAGS`, so the compiler and flags are the default
library's. The file goes beside the default library:
`gridrouter/libgridrouter_trace_<hash>.dylib` on macOS (`.so` on Linux,
`gridrouter_trace_<hash>.dll` on Windows), or beside `GRIDROUTER_LIB` if that
is set. `<hash>` covers the platform, `CC`, `GRIDROUTER_ARCHS` and
`GRIDROUTER_CFLAGS`, so a change of flags builds a new file. Like the default
library, it is rebuilt when the C source is newer.

The default library is not rebuilt when only `GRIDROUTER_CFLAGS` changes
(`build()` compares file times). To test other flags, give each flag set its
own `GRIDROUTER_LIB` path in a directory that already exists.

### KiCad boards

```python
from gridrouter.kicad_trace import dump_board

stats = dump_board(rec, board, pcbnew, "placed", origin=(OX, OY), stackup=STACKUP)
```

`dump_board` writes a `pcbnew` board as one `BRD ` chunk: layers, stackup,
nets, footprints, pad shapes per layer, holes, graphics, text as glyph
outlines, zone outlines and fills, tracks and vias. It only reads the board,
and `pcbnew` is passed in, as for `gridrouter.kicad.emit`. `stackup` is a list
of `(name, thickness_mm[, er])` from top to bottom, because `pcbnew` does not
give the stackup to Python. A dielectric made of several sub-layers may be
given as `(name, [(sub_name, thickness_mm, er), ...])`; it is written as one
item per sub-layer, named `"<name> <sub_name>"`.
`gridrouter.kicad_trace.flatten_stackup(stackup)` does this (a flat list
passes through unchanged) and raises `ValueError`, naming the item, for
anything else. The returned dict counts what was written, what
was approximated (arcs, circles) and what was skipped. Write a "placed" board
before routing and a "final" one after the last zone fill and DRC.
`tests/test_kicad_trace.py` tests it in KiCad's Python (`make test-kicad`).

The dongle's `gen_pcb.py` records a trace when `GEN_PCB_TRACE_FILE` is set
to an output path (on the dongle's `visual-router` branch). Unset, none of
its trace code runs.

### Without KiCad

```sh
python3 examples/record_bench.py OUT.grtrace                 # the tests/bench.py board, 21.8 MB
python3 examples/record_bench.py OUT.grtrace --size small    # an 80 x 50 board, about 200 KB
python3 examples/record_bench.py OUT.grtrace --timing        # also times Router and TracedRouter
```

These write a synthetic `BRD ` board (outline, pads, keep-outs, and the
routed tracks in the "final" board), so the viewer has a board to draw. The
small board has a rip-up, a failed plane drop and a repeated search. It is
the viewer's test sample, `viewer/core/tests/data/small.grtrace`.

### Reading a trace

```sh
python3 -m gridrouter.tracefile summary run.grtrace   # counts: chunks, searches, nets, failures
python3 -m gridrouter.tracefile dump run.grtrace      # one line per chunk
python3 -m gridrouter.tracefile check run.grtrace     # structure, ids and copper bookkeeping
```

`check` prints errors, then warnings, then one summary line. It exits 1 if
there is an error (a corrupt chunk, an id out of sequence, a bad cell, a
rip-up of copper that does not exist), and 0 for a clean file or one with
warnings only. In Python, `gridrouter.tracefile.read_trace`, `replay` (the
copper alive at any chunk) and `check` do the same.

### Size and speed

Measured on 2026-11-23 on an Apple Silicon Mac:

| Run | Without recording | With recording | Trace file |
|---|---|---|---|
| `tests/bench.py` board, `examples/record_bench.py --timing` | 1.30 s | 1.35 s (about 3 to 4 % more) | 21.8 MB |
| the dongle's board, `gen_pcb.py` | 16 s | 17 s (about 1 s more) | 145.8 MB |

Most of a trace is wavefronts, and most of those come from searches that
fail: a failed search expands every cell it can reach. A search that repeats
an earlier one exactly stores a reference instead of its wavefront. A `BRD `
chunk of the dongle's board is about 0.7 MB and took 0.13 s to write.

### What a trace does not capture

Direct writes to `T`, `W` and `novia`, anything done before `attach`,
attribute changes after it, edits of the bookkeeping lists by user code,
calls that raise (other than `search`, `route_net` and `drop_to_plane`) and
the warnings (`r.warnings`, `on_warning`) are not recorded. The format specification lists these in section 14, "What the
format does not capture". The dongle writes its direct grid writes as `mark`
notes.

## How it works, and how it differs from the reference

### Same results

The C heap orders entries by `(f, d, layer, idx, dir)`, the same key the
reference pushes into `heapq`. Distances only ever strictly decrease, so no two
entries are equal. Any correct priority queue therefore pops exactly the same
sequence as the reference, which means the same paths, not just the same
costs. Ties are broken the same way and inconsistent heuristics behave the
same way. The tests check the path, cost, `new_via` and expanded-state count of
every search against the oracle.

### Speed

- **Search.** Flat arrays, with `dist` as int32 and a 1-byte predecessor code
  per state. Only touched states are reset after a search.
- **Priority queue.** One binary min-heap per f value, plus a cursor at the
  lowest non-empty f. A* pops f in nearly increasing order and many entries
  share an f, so each heap stays shallow. Pushes below the cursor are handled,
  so the order is exact for any costs. Keys with f >= 2^20 go to a single
  overflow binary heap.
- **Profiling notes.** Pop latency was most of the run time. Neither
  branch-free child selection nor a 4-ary heap helped measurably; the per-f
  buckets gave about 1.3x.

### Incremental rip-up

After `snapshot()`, every disc, path or via claim by a net is also recorded in
a per-cell linked list of owning nets and in a per-net list of cells.
`rip(net)` walks that net's list, unlinks it, and recomputes each cell from
the snapshot value and the remaining owners. This uses the same claim rule, so
the result is identical to the reference's "restore snapshot, replay every
other net". There is no copying and no replay. The tests check this against a
fresh router and against the oracle's `rebuild()`.

### Deviations

1. **Constants.** All constants are constructor parameters. Nothing is read
   from module globals or from `GEN_PCB_STRICT`; pass `strict=` instead.
2. **Output.** `emit(board, netinfo, names)` is replaced by `routes()` (plain
   data) and `gridrouter.kicad.emit(...)` (takes `pcbnew` as an argument).
   `routes()` does not modify the router. The reference `emit` pruned spurs
   from `self.edges` in place.
3. **No `snap` or `own`.** There is no `snap` attribute and no `own` dict. Use
   `owners()`, `hardT`, `hardW` and `hard_novia`. `rebuild(drop)` keeps its
   signature and result.
4. **Unlogged commits after `snapshot()`.** A `commit` / `add_via` made outside
   `route_net` after `snapshot()` belongs to its net. It is removed only when
   that net is ripped. In the reference such claims, and the `end_via` of any
   post-snapshot commit, silently vanished at the next rip-up of any net,
   because `rebuild` replays only `log` and the log has no `end_via` field.
   This looks unintended. When this library was written, it could not happen
   in the dongle's `route_all`, which called `drop_to_plane`, the fan-out
   commits and `EXTRA_VIAS` only before `snapshot()`. The dongle's code has
   changed since, so this has not been re-checked.
5. **Rectangle claims after `snapshot()`.** `claim_rect` / `add_pad` /
   `block_rect` / `block_cells` after `snapshot()` are permanent. In the
   reference they were lost at the next rip-up.
6. **Direct grid writes after `snapshot()`.** Direct writes to `T` / `W` /
   `novia` after `snapshot()` are not tracked. A later rip-up of a net that
   covers the cell recomputes it from the snapshot, so use `block_cells`
   instead. Before `snapshot()`, direct writes behave exactly as in the
   reference.
7. **`route_net` before `snapshot()`.** It skips the relaxed (rip-up)
   attempts. The reference raised `AttributeError`.
8. **`ewidth` is a copy.** It is stored per net internally; the property
   returns a fresh flat dict.
9. **Limits.**
   - At most 8192 cells per side, 16 directions, disc radius 255, 8 layers.
   - Path costs must stay below 2^31. A search that overflows raises
     `RouterError`; the reference used unbounded ints.
   - Cells passed in must lie inside the grid. The reference would silently
     wrap a negative index; this raises `RouterError`.
   - Costs must be non-negative, which the reference assumed too.
10. **Trace hook.** The C core has a hook that records each search's
    wavefront (`rt_trace`, `rt_trace_count`). It is compiled only with
    `-DRT_TRACE`, into the separate library that `gridrouter.recorder` builds
    (see [Tracing](#tracing)). Without that flag the machine code is the same
    as before the hook was added (checked on 2026-11-23: `otool -tv` of
    `gridrouter.c` from `main` and from this branch, compiled with
    `cc -O2 -std=c99 -c` on arm64, is identical). The hook only reads the
    search's state, so tracing never changes a result: `tests/test_trace.py`
    and `tests/run_traced.py` compare `Router` with `TracedRouter`.
11. **Duplicate source cells.** If `search` is given the same source cell
    more than once (a list or an `array`, not a set), the C core pushes it
    once and skips the copies. The reference pushes every copy into its heap
    and expands each one, so its expanded-state count is higher by one for
    each extra copy. Paths, costs and `new_via` are identical. Observed on
    2026-11-23 on a 40 x 30 grid, with one source cell and one target cell:
    with the source listed twice, the reference counted 3562 expanded states
    and C 3561 (892 and 891 with a goal); listed three times, 3563 and 3561.
    The path and the cost (282) were the same in every case. This predates
    tracing; it was found while testing the trace. `route_net` and
    `drop_to_plane` pass no duplicates, and the oracle tests pass sets, so
    neither is affected.
12. **N layers.** `layers=` and `layer_cost=` are new; the reference has two
    layers. Without them nothing changes. With them the specification is
    `tests/ref_router_ml.py`, the reference generalised to N layers.
13. **Per-net settings.** `set_net`, and the `no_via` and `via_cost`
    arguments of `search` and `route_net`, are new; the reference has
    neither. With nothing set nothing changes. With them the specification is
    `tests/ref_router_ml.py`'s search (`no_via`, `via_cost`), called by the
    reference's own `route_net`. `drop_to_plane` on a `no_via` net searches
    nothing and fails the pad (reason `no_via`).
14. **Locked nets.** `lock`, `unlock` and `locked` are new, and `rebuild` now
    returns the names it skipped (`[]` when nothing is locked; it returned
    `None`). With no net locked nothing else changes. With locks the
    specification is `tests/ref_router_ml.py`'s pins: its relax search sees the
    snapshot grid folded with the locked nets' claims, its `rebuild` skips
    their names and replays them, and `snapshot()` ends every lock.
15. **Net classes.** `classes=`, `rules=`, `merge_levels=`, `edge_safe=`,
    the `cls` / `allow_fallback` settings, the `cls` arguments of `search`,
    `commit` and `add_via`, `add_pad(..., allow_vias=)` and
    `routes(sizes=True)` are new; the reference has two fixed widths. Without a
    class table nothing changes. In class mode the specification is
    `tests/ref_router_ml.py`'s class mode, with the levels, radii and margins
    of `class_table()` ([Net classes and levels](#net-classes-and-levels));
    `route_net`'s attempt list is the reference's with the class in place of
    `wide` and the fallback class in place of the thin width, tried only when
    the net allows it. A pad's margins come from its net's class when
    `add_pad` is called, so a class set later does not change pads already
    added. `width[net]` is the widest class laid (the reference keeps the thin
    width after a thin fallback in `drop_to_plane`).
16. **Links layers and planes.** A `"links"` layer was searched like a
    `"route"` layer until this version; it now holds only short links near
    their pads, inside its areas, and its plane's keys are new (the reference
    has neither). A links layer with no plane and a `link_max` longer than the
    board is searched exactly as a route layer (`tests/test_layers.py`). The
    search's links masks and via bans have `tests/ref_router_ml.py` as their
    specification; the refusals (`link_too_long`, `link_split`, `via_split`)
    and the retries are new behaviour of `route_net` and `drop_to_plane` with
    no reference, tested in `tests/test_links.py`. `link_too_long` is checked
    on the path found, after the search: the links mask bounds a link's ends,
    not its length. A plane may also be on a layer of mode `"none"`, where only
    vias (and pads and fixed copper) cut it.
17. **Fixed copper.** `add_fixed_segment`, `add_fixed_via` and `cluster` are
    new (the reference had none: the dongle's generator wrote the grids and
    `padcell` itself). A router with no fixed copper is unchanged. Fixed copper
    is claimed by exact distances from its centre line rather than by discs at
    grid points, and its centre-line cells are written over other nets' claims,
    tested against a `Fraction` brute force in `tests/test_fixed.py`.
18. **Reservations.** `reserve`, `release`, `release_net`, `reservations`,
    `reservation` and `block_vias` are new; the reference has none. With no
    reservation nothing changes. With them the specification is
    `tests/ref_router_ml.py`'s reservations (made after the snapshot): an
    active one folded into the grid and the snapshot grid as a pinned net's
    claims are, a used one folded nowhere, the relax ban, use on commit and
    restore when `rebuild` drops the net. A reservation made before the
    snapshot, `area`, `block_vias` and the release identity are tested
    against a router that never reserved (`tests/test_lock_reserve.py`).
19. **Per-net rip budget and rip-cycle report.** `set_net(net, max_rips=N)`
    is new (the reference has one budget for all nets). With no budget set,
    or a budget never reached, routing is the reference's
    (`tests/test_reports.py` against the oracle). A net that reaches its
    budget skips its relaxed attempts, as the reference does at `MAX_RIPS`;
    there is no reference for that, it is tested in `tests/test_reports.py`.
    The `rip_cycle` and `net_rip_budget` warnings are reports and change
    nothing.

20. **Reports and warnings.** `failures`, `failure_reasons()`, `fallbacks`,
    `warnings`, `queue_remaining`, `on_warning` and `last_status` are new; the
    reference has none. They change no result. The warnings (`rip_budget`,
    `net_rip_budget`, `rip_cycle`, `direct_write`, `plane_split`,
    `plane_baseline`) go by default to `warnings.warn` as a
    `GridrouterWarning`, so a run that the reference ran silently may now print
    warnings on stderr. Tested in `tests/test_reports.py`.
21. **Escape planner.** `gridrouter.escape` is new; the reference has no
    planner (the dongle's generator used a hand-written escape table). It reads
    the router and lays its plan only with the public, recorded calls
    (`add_fixed_via`, `add_fixed_segment`, `reserve`, `commit`), so it adds no
    behaviour to the router itself. It has no reference; `tests/test_escape.py`
    re-measures every escape and refusal on its own.

### Behaviour of the reference that is kept but worth knowing

- **The heuristic can be inadmissible.** It aims at the pad centre with only
  a 3-cell (30) allowance. For a target cell more than 3 cells from the
  centre (a long pad), it can overestimate, and A* may return a slightly
  costlier path than the optimum. This is reproduced exactly.
- **Ties favour smaller `d`.** Among equal f, `heapq` pops the smaller `d`,
  the state nearest the source. A* then explores a whole f-contour before
  reaching the goal. Preferring larger `d` would explore far fewer states,
  but it would change paths, so it was not done.
- **No vias through contested claims in `relax` mode.** `via_ok` still looks
  at the live W grid, so a via can never be placed through another net's
  rippable claims; only tracks can.
- **Contested sources are free.** A source cell claimed by another net after
  the snapshot is accepted in `relax` mode without `rip_cost`.
- **`width` is not restored on rip-up**, as in the reference. It only affects
  the per-net width record, which `route_all` does not use for output.

## Test and benchmark results

Measured on 2026-11-21 on an Apple Silicon Mac, Apple clang 21, `-O2`.

### Correctness

`tests/run_all.py` passes in both Python 3.13 (arm64) and KiCad's
Python 3.9.13 (arm64). A smaller run also passes on the x86_64 slice, under
`arch -x86_64`.

**Search vs oracle** (`test_search.py`). 250 random boards per direction
table. Each board is 25-90 x 20-70 cells with:

- pads of random size, layer and power;
- keep-outs and direct BLOCK writes;
- committed tracks and vias before and after the snapshot.

Each board gets 20 random searches covering all 32 combinations of
wide / goal / max_cost / via_goal / relax.

| Direction table | Searches | Found a path | Cost mismatches | Path mismatches | `new_via` / expanded-count mismatches |
|---|---|---|---|---|---|
| 8 directions | 5000 | 2704 | 0 | 0 | 0 |
| STRICT (4 directions) | 5000 | 2754 | 0 | 0 | 0 |

Every board also checks that all grids, edges, stubs, vias and widths, and
`via_ok` on sampled cells, are identical between C and oracle.

**Rip-up** (`test_ripup.py`):

- **A/B, 800 random cases.** Nets A and B are committed interleaved, with
  vias, end vias and overlapping claims; A is sometimes a net that also owns
  pads. Ripping A leaves the grids and bookkeeping identical to a fresh router
  that only committed B. Ripping B as well restores the snapshot. In 1 case in
  8 the oracle's own `rebuild()` agrees too.
- **A/B with real routing, 36 cases.** `route_net` routes both nets, then A is
  ripped. All 36 are identical to a fresh router.
- **End to end, 16 congested boards.** Each board has 6-14 nets plus a plane
  net dropped with `drop_to_plane`, routed with the `route_all` queue loop.
  That is 435 `route_net` calls and 202 rip-ups. After every call, the grids,
  bookkeeping, log order, ripped lists, failures, rip count and final
  segments / vias are identical to the oracle.

**Net classes** (`test_classes.py`, 2026-12-02): the table that gives the 2-level
constants reproduces `tests/ref_router.py` on 16 congested boards (275 `route_net`
calls, 102 rip-ups, identical after every call); random class tables match
`tests/ref_router_ml.py` on 16 boards at 2 layers (215 nets, 104 rip-ups, 22
fallbacks) and 10 at 4 layers, every level and no-via plane after every call; 16
random class boards (836 segments, 73 vias) pass the exact clearance check; `R(s)`
equals its formula on 400 cases and never claims fewer cells than a brute-force count.

### Speed (`tests/bench.py`)

The benchmark uses a 501 x 361 grid (a 50 x 36 mm board, like the OBD-II dongle)
with 249 pads, 76 nets and an antenna keep-out. Half of the nets are routed
first as obstacles; the search timings use the first connection of each of
the other 38 nets.

| Test | Oracle (Python 3.13) | C | Speed-up |
|---|---|---|---|
| 38 thin searches | 12.88 s (232 k states/s) | 0.194 s (15.4 M states/s) | 66x |
| 38 wide searches | 11.66 s | 0.173 s | 67x |
| 38 relaxed searches | 2.62 s | 0.044 s | 60x |
| commit 77 paths | 0.051 s | 0.0011 s | 46x |
| rip-up of one net (`rebuild`) | 0.11 s | 0.00003 s | about 3400x |
| **whole board, `route_all` loop** | **84.9 s** | **1.27 s** | **67x**, identical result |
| whole board, `--strict` | 17.2 s | 0.36 s | 48x, identical result |

Strict searches are short, so fixed per-call overhead weighs more.

The reference's `rebuild` costs about 0.1 s here, and more with more nets
routed. On rip-up-heavy runs the overall gain should be higher than the 67x
of this lightly ripped benchmark.

### On the real board

On the OBD-II dongle's board, the old pure-Python router took 16 to 38 minutes
per run and often finished with 1 to 10 nets unrouted. With this library the
whole board routes in about 11 to 17 seconds, including rip-ups and the
dongle's clean-up passes. One run during development reported 779 segments, 138 vias
and 16 rip-ups in 16 s.

These numbers come from the development session logs. They are not a
controlled comparison: the board, its placement and the routing code all
changed between the two. Several of the nets that were left open by the old
router were caused by placement problems, which were found and fixed once
runs became fast.

## How the OBD-II dongle uses it

The dongle's board generator, `scripts/gen_pcb.py` in the dongle repository,
puts this folder on the import path and builds a router with its own grid,
spacings and costs. It looks for the router in a folder named `router` beside
the dongle repository, or in the folder named by the environment variable
`GRIDROUTER_PATH`. So clone this repository as `router` beside the dongle, or
set that variable (`REPO` is the dongle repository's root):

```python
sys.path.insert(0, os.environ.get("GRIDROUTER_PATH", os.path.join(REPO, "..", "router")))
import gridrouter
from gridrouter.kicad import emit as emit_routes

def make_router():
    return gridrouter.Router(
        NX, NY, G, strict=STRICT,
        wrong_way=WRONG_WAY, diagonal=DIAGONAL,
        via_cost=VIA_COST, rip_cost=150, max_rips=MAX_RIPS, bend_45=12, bend_90=40,
        track=TRACK, track_wide=TRACK_PWR,
        r_track=(3, 5), r_wide=(5, 7), r_via=(5, 7), r_via_space=8,
        pad_clear=(0.30, 0.50), pad_novia=VIA_DIA / 2 + 0.1,
        edge_margin=(RULES["edge"] + 0.15, RULES["edge"] + 0.35))
```

The dongle's defaults differ from this library's: wrong-way cost 2.0,
diagonal 1.5, via cost 400 and up to 600 rip-ups. Environment variables in
`gen_pcb.py` can change them. It also sets `skip_joined_stubs = True`.

The dongle uses none of the newer features. With its settings the router gives
the same board as before; the dongle's board is regenerated and compared after
each change here. It now sees `rip_cycle` warnings on stderr when its rip-up
goes round in circles (a `GridrouterWarning`, see
[Reports and warnings](#reports-and-warnings)); its output is unchanged.

Before `snapshot()`, `gen_pcb.py` writes the live `novia` grid directly to
route the CAN bus wires without vias. It saves the grid, fills it with the
value 2 using `ctypes.memset`, routes the two wires, then puts back every cell
that still holds 2. This relies on the rule above: direct grid writes are
exact before `snapshot()`. After `snapshot()` the same trick leaks a via when
the call rips up another net (`tests/test_novia.py`); `set_net(net,
no_via=True)` is the replacement (see [Per-net settings](#per-net-settings)).

On its `visual-router` branch, `gen_pcb.py`'s `protect()` keeps a net from
being ripped by writing its code into `hardT` / `hardW` where they are 0, and
clears those cells after the `route_net` call. Direct writes like these do not
mix with locks and reservations: the next `unlock` or `snapshot()` recomputes
a locked net's cells (the snapshot warns), and clearing the cells afterwards can
wipe a reservation that was restored meanwhile. A dongle that adopts locks or
reservations should first move to `r.lock(net)` before the call and
`r.unlock(net)` after it (which also refuses `route_net` on the protected net,
and rip-up never selects it; see [Locked nets](#locked-nets)), and to
`block_vias` and `set_net(net, no_via=True)` instead of writing `novia`.

**Adopting any newer feature makes the dongle's traces format 2.0.** Its
recorder writes format 1.0, which refuses the newer features; with
`Recorder(path, major=2)` it records them, but the viewer cannot open a 2.0
trace yet.

Read the dongle's `scripts/gen_pcb.py` (`make_router` and `route_all`) for the current
details. This README does not track its line numbers.

## Platforms

- **macOS (Apple Silicon):** built and tested. Tests pass in Python 3.13 and
  in KiCad 10's bundled Python 3.9. A smaller run also passed on the x86_64
  slice under Rosetta.
- **Linux (untested):** the module builds `gridrouter/libgridrouter.so` with
  `$CC` (default `cc`) and `-shared -fPIC`. The Makefile does the same. This
  has never been run.
- **Windows (untested):** the module builds `gridrouter\gridrouter.dll`. It
  uses `$CC` if that is set, otherwise the first of `cl`, `gcc` and `clang`
  found on `PATH`. For `cl` (MSVC), run Python from an "x64 Native Tools
  Command Prompt" so the compiler is on `PATH`. The compiler must target the
  same architecture as your Python (64-bit for 64-bit). MSVC has no 128-bit
  integer type, so the C code then uses a two-part key that sorts in the same
  order. That code has been tested on macOS: the full test suite passes with
  it forced on (`GRIDROUTER_CFLAGS="-DRT_NO_INT128 -Werror"`). MSVC itself has
  not been tried. The DLL is copied into place, not renamed, so close other Python
  processes that have it loaded before a rebuild. You can also build the DLL
  yourself and set `GRIDROUTER_LIB` to its path. The Windows build itself
  has never been run.
  The Makefile is for macOS and Linux only.
- **Visual Gridrouter:** macOS on Apple Silicon only (see
  [Visual Gridrouter](#visual-gridrouter)); Windows and Linux clients are
  planned, not built.

## What is untested

- **8 layers** are tested on synthetic boards only (`test_search_ml.py`,
  `test_layers.py`, `test_netopts.py`). The real boards have 4 layers.
- **Linux and Windows** builds have never been run, and neither has the traced
  library on them (see [Platforms](#platforms)). Tracing has been run only on
  macOS on Apple Silicon, in Python 3.13 and in KiCad 10's Python 3.9.
- **Format 2.0 traces have no viewer support yet.** The viewer refuses them with
  a plain message. The Python reader, `check` and `replay` read them.
- **The open band of the neck test.** The router counts plane pieces at a band
  of levels, not at the exact shrink. A pocket at most about `2.6 * cell + e`
  over the shrink size, behind a neck at most that much under `min_neck`, may
  be missed (`e` is how far a cut disc's cells reach past its circle); necks a
  little wider and pockets a little smaller may be refused although
  `planes.py` would pass them ([The neck test](#the-neck-test)).
- **KA-1 does not meet its unconnected target**: 16 unconnected items against at
  most 2. The causes: placement or design limits (also failed in the
  reference), pockets at the grid's claim radii, congestion (rip-up cycles and
  the spent budget), two nets competing for the same room at U2, the 5 mm cap on
  plane drops, and a gap in the test driver (no mask for a partial plane).
- **The KiCad-Python exit.** Scripts that run under KiCad's Python and import
  `pcbnew` (`test_kicad_emit.py`, `test_kicad_trace.py`, `test_boards.py`,
  `tests/boards/driver.py`, `tests/boards/genpcb_ref.py`) flush their output
  and leave with `os._exit`, because `pcbnew`'s SWIG objects can crash KiCad's
  Python in its final clean-up (a SIGSEGV in `Py_FinalizeEx` after the work is
  done). They also keep removed `pcbnew` objects referenced: freeing the proxy
  of a removed track breaks SWIG's types for the rest of the process. This is a
  workaround, not a fix: `os._exit` skips Python's normal shutdown, so
  `atexit` handlers do not run.
- **Links: ban-and-retry is not complete.** After a refused link, `route_net`
  bans the run and searches again a few times; this can miss a valid link, and
  the pad then fails with the last refusal's reason.
- `rt_novia_rect` has no unit test of its own (see [C functions](#c-functions)).

## Where this came from

An AI assistant (Claude Code) wrote this library as part of an experiment in
AI-driven hardware design: the [Bluetooth OBD-II dongle](https://github.com/teklabsdigital/hw-obd2-dongle).
The dongle's first router was written in pure Python and took 16 to 38 minutes
per run. The human engineer asked for something faster. A separate AI agent
then built this library, with the Python router as its specification. The
tests compare every result with that original code, which is kept unchanged in
`tests/ref_router.py`.

The routing ideas are textbook ones: Lee / A* maze routing on a grid, rip-up
and reroute, and a preferred direction per layer. The code is original to this
project.

## Licence

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 Trevor Attema, Teklabs Digital.
The licence covers the router, the trace recorder and the Visual Gridrouter
viewer (`viewer/`). The source files added with the recorder and the viewer
carry an `SPDX-License-Identifier: MIT` header.

The project contains no third-party code. It needs only the Python standard
library and a C99 compiler and, for the viewer, the C++ standard library and
Apple's system frameworks. `tests/ref_router.py` is the original Python router
from the [Bluetooth OBD-II dongle](https://github.com/teklabsdigital/hw-obd2-dongle)
project (same author, MIT). The viewer's default colours, layer names and draw
order follow KiCad's so that boards look familiar; the colour values were read
from KiCad 10.0.8, and no KiCad source code is included.

KiCad is a trademark of its respective owner. This project is not part of
KiCad and is not affiliated with or endorsed by the KiCad project. It reads
and writes KiCad boards only through KiCad's own Python API (`pcbnew`).
