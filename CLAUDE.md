# CLAUDE.md: instructions for AI assistants

## What this is

`gridrouter` is a PCB grid (maze) router. `Router()` with no newer argument is the 2-layer router of the reference. With the newer options it routes 2 to 8 layers (`layers=`, each of mode `route`, `links` or `none`), with net classes (`classes=`: one grid level per kind of victim), planes kept in one piece (`plane_net` on a `links` or `none` layer), fixed copper (`add_fixed_segment`, `add_fixed_via`), reservations and no-via areas (`reserve`, `block_vias`) and locked nets (`lock`). Every newer behaviour is off by default.

- The core is in C: `gridrouter/gridrouter.c` and `gridrouter.h`. It holds the A* searches (`rt_search`, and the general `rt_search_ml`), the occupancy grids and levels, claims, rip-up, pins and reservations, and the plane checks.
- The wrapper is in Python: `gridrouter/__init__.py`, loaded with `ctypes`. It holds the `Router` class, the bookkeeping, the reports and warnings, and the per-net driver.
- `gridrouter/kicad.py` turns the routes into KiCad objects. The caller passes in `pcbnew`.
- `gridrouter/escape.py`: the fine-pitch escape planner (README "Escape planner"). It is optional, pure Python, and imported on its own (`from gridrouter import escape`). It reads router internals, so a change to any of these can break it without failing the other tests:
  - `Router` attributes and methods: `_ct`, `_class_of`, `_grid`, `_lk` (its `planes` and `area`), `_plane_test`, `_cut_via_r`, `_fixed_dists`, and the public `via_ok`, `net_settings`, `layer_modes`, `layer_names`, `r_track`, `r_via`, `NX`, `NY`, `NL`, `G`;
  - module functions of `gridrouter`: `_nm`, `disc` and `fixed_cells` (the module function, not the method `Router.fixed_cells`).

  After changing any of them, run `tests/test_escape.py`.
- Tracing (optional, off unless asked for; README "Tracing"):
  - `gridrouter/recorder.py`: `load_traced()` builds a second library with `-DRT_TRACE`; `TracedRouter` (a `Router` subclass on that library) and `Recorder` write a trace file.
  - `gridrouter/tracefile.py`: the trace file writer, reader, `check`, `replay` and the `python3 -m gridrouter.tracefile` command line.
  - `gridrouter/kicad_trace.py`: `dump_board` writes a `pcbnew` board into a trace. The caller passes in `pcbnew`.
  - `docs/TRACE_FORMAT.md`: the file format, versions 1.0 and 2.0, the only contract between the recorder and the viewer.
  - `examples/record_bench.py`: records the benchmark board, or a small board, without KiCad.
  - `viewer/`: Visual Gridrouter, the native app that replays traces. It reads format 1 only and refuses a 2.0 trace with a plain message. It has its own rules: read `viewer/CLAUDE.md` before changing anything under `viewer/`.
- Tests:
  - `tests/ref_router.py`: the oracle, frozen.
  - `tests/ref_router_ml.py`: the generalised oracle, for N layers, levels and the newer options.
  - `tests/boards/`: the real-board (KA) harness: `driver.py` (routes a copy of a KiCad board with the public API, runs DRC and the plane check), `kifiles.py` (KiCad file readers) and `genpcb_ref.py` (the dongle generator's reference run). `tests/test_boards.py` runs it.
- It uses only the Python standard library and a C compiler. The library is built automatically on first use (`build()`, called by the first `Router()`), and again whenever the C source is newer. Importing the package does not build it.

It was written by an AI assistant to speed up the board generator of the Bluetooth OBD-II dongle (https://github.com/teklabsdigital/hw-obd2-dongle). That generator is its main user. See `README.md` for the full API and the model.

## Build and test

```sh
python3 -c "import gridrouter; gridrouter.build()"   # builds gridrouter/libgridrouter.dylib (.so on Linux, gridrouter.dll on Windows) if needed
python3 tests/run_all.py           # all tests, about 1 to 2 minutes
GRIDROUTER_TEST_SCALE=0.2 python3 tests/run_all.py    # quick run (macOS / Linux shell)
python3 tests/bench.py             # timing, C against the Python reference
make test-kicad                    # tests in KiCad's Python, including the pcbnew emit test and test_kicad_trace.py (macOS path in the Makefile)
python3 tests/run_traced.py        # the suite again with TracedRouter(check=True) and a recorder; a separate, slower gate
GRIDROUTER_KA_DIR=/path/to/evidence make test-boards   # real-board tests KA-1..KA-7 in KiCad's Python
```

- `VAR=value command` is the macOS / Linux shell form. In Windows PowerShell (untested): `$env:GRIDROUTER_TEST_SCALE="0.2"; python tests\run_all.py`.
- `GRIDROUTER_LIB` sets where the built library goes. Use it if the folder is read-only, or to keep build output out of the source tree.
- `test_kicad_emit.py` and the board tests of `test_kicad_trace.py` are skipped outside KiCad's Python.
- `run_all.py` includes `test_trace.py` (trace hook against the oracle, `Router` against `TracedRouter`, file format, reader checks) and `test_force_ml.py`. `run_traced.py` is not part of `run_all.py`.
- `run_traced.py` runs `test_api`, `test_search`, `test_ripup`, `test_kicad_emit`, `test_layers`, `test_novia`, `test_netopts`, `test_lock_reserve`, `test_classes`, `test_links`, `test_fixed`, `test_escape` and `test_reports`. The files in its `MAJOR2` set use features that only format 2.0 records, so they are always recorded as 2.0. A new test file that should run traced must be added to its `FILES`, and to `MAJOR2` if it uses such a feature.
- `GRIDROUTER_FORCE_ML=1`, set when a `Router` is made, sends every search of the default router through `rt_search_ml`. It is for tests only. `test_force_ml.py` (in `run_all.py`) runs `test_search`, `test_ripup`, `test_trace` and `test_netopts` with it: the standing guard against the two searches drifting apart, including the copied trace hook. Keep both searches in step.
- `make test-boards` runs `tests/test_boards.py` (KA-1 to KA-7). It needs KiCad's Python and `GRIDROUTER_KA_DIR`; without the folder the board tests are skipped with a reason. `GRIDROUTER_KA_OUT` sets where the figures go. It currently fails on KA-1 by design: KA-1 does not meet its unconnected target (16 against at most 2), and the test stays strict until it does. A full run takes several minutes.
- **The KA evidence folder (`GRIDROUTER_KA_DIR`) is read-only.** Copy what you need to a temporary folder before use, never write into it (KiCad's lock files count), and never write its path into a repository file: say `GRIDROUTER_KA_DIR`.
- **Scripts under KiCad's Python.** Any script run under KiCad's Python that imports `pcbnew` must flush stdout and stderr and leave with `os._exit(rc)`, or KiCad's Python can crash in its final clean-up (SWIG teardown). It must also keep removed `pcbnew` objects referenced (for example in a module-level list): freeing the proxy of a removed track breaks SWIG's types for the rest of the process. See `tests/test_kicad_emit.py`, `tests/test_boards.py` and `tests/boards/driver.py`.

### Full matrix for trace work

`build()` does not rebuild the default library when only `GRIDROUTER_CFLAGS` changes; it compares file times. So give each flag set a fresh `GRIDROUTER_LIB` path, in a directory that already exists (`build()` does not create it). The traced library goes beside it, under a name that includes a hash of the flags. After any change to the C core, `recorder.py` or `tracefile.py`, run at full scale:

```sh
python3 tests/run_all.py
python3 tests/run_traced.py
mkdir -p /tmp/gr_noint128
GRIDROUTER_LIB=/tmp/gr_noint128/libgridrouter.dylib GRIDROUTER_CFLAGS="-DRT_NO_INT128 -Werror" python3 tests/run_all.py
GRIDROUTER_LIB=/tmp/gr_noint128/libgridrouter.dylib GRIDROUTER_CFLAGS="-DRT_NO_INT128 -Werror" python3 tests/run_traced.py
make test-kicad
```

Use a new directory instead of `/tmp/gr_noint128` if it may hold a library built from older flags. On Linux the library name ends in `.so`.

## How it is tested: equivalence with the oracle

`tests/ref_router.py` is the original pure-Python router, copied unchanged. Only its constants can be set from outside. It is the specification, and it stays frozen.

**The C router must give identical results to it:**

- the same paths, not just the same costs;
- the same `new_via` flags and expanded-state counts;
- the same grids, edges, stubs, vias and widths;
- the same rip-up sequence.

The tests check all of this on random boards (`tests/common.py`). The C priority queue pops in exactly the same order as Python's `heapq`. That is why the paths match, not only the costs.

`tests/ref_router_ml.py` is the generalised oracle: the reference generalised to N layers and levels, with the newer options (per-net settings, pins, classes, links masks and bans, reservations). It is the specification of those options. `tests/test_ref_ml.py` proves it identical to `ref_router.py` at the defaults (searches, rip-up, routed boards). Change `ref_router_ml.py` only to model a new option, and keep `test_ref_ml.py` passing.

Do not "fix" either oracle to match a change in C. If a change is meant to alter behaviour, make it optional and off by default, so the oracle tests still hold. `skip_joined_stubs` is an example. Then add a test for the new option.

## Rules for changes

1. Run `python3 tests/run_all.py` after every change. Run the full scale before you say the work is done, not only the quick run.
2. Keep the C and the Python wrapper in step. A change to a C function signature must also change:
   - its `ctypes` signature table in `_load()` in `__init__.py`;
   - the declaration in `gridrouter.h`.

   The trace hook follows the same rule with its own places:
   - all trace code in `gridrouter.c` and `gridrouter.h` stays inside `#ifdef RT_TRACE`, so the default build does not change;
   - the `ctypes` signatures of `rt_trace` and `rt_trace_count` are in `load_traced()` in `gridrouter/recorder.py`, not in `_load()`;
   - a change to the trace hook's behaviour or to what the recorder writes must follow `docs/TRACE_FORMAT.md`; a change to the format is a change to that document first.

   `recorder.py` reuses code from `__init__.py` instead of copying it, so a change there can break tracing without failing `run_all.py`'s other tests:
   - `load_traced()` runs `build()`, `_build_windows()` and `_load()` with their module globals replaced (a copy of the module's globals with `os` replaced by a copy whose `environ` has `-DRT_TRACE` added to `GRIDROUTER_CFLAGS`, `_lib_path` returning the traced path, and `_lib` a private cache). These functions must keep reading the environment through `os.environ`, the path through `_lib_path()`, and call `build()` and each other by their global names.
   - `TracedRouter.__init__` runs `Router.__init__` with `_load` replaced by `load_traced`. `Router.__init__` must keep getting its library by calling the global `_load()`. `TracedRouter.__init__` also binds the constructor's arguments by name to read `edge_margin`.
   - `TracedRouter` overrides `search`, `route_net`, `drop_to_plane`, `commit`, `add_via`, `rip`, `rebuild`, `snapshot`, `set_net`, `lock`, `unlock`, `add_pad`, `claim_rect`, `block_rect`, `block_cells`, `claim_disc`, `add_fixed_segment`, `add_fixed_via`, `reserve`, `release`, `release_net` and `block_vias`, with the same signatures (`test_signatures` in `test_trace.py` checks these 22), and relies on which of them call which (spec section 5).
   - `Router.search` must keep leaving the extra query fields of the search it ran in `self._sq` (the recorder reads and clears them for `SRCH`), and `route_net` and `drop_to_plane` must keep passing their extras for one search to it through `self._qin` (bans, via bans, seeds, and whether the links layers are masked out).

   After any change to `build()`, `_build_windows()`, `_load()`, `_lib_path()`, `Router.__init__` or those methods, run `tests/test_trace.py` and `tests/run_traced.py`.

   **Recording rule for a new state-changing call.** Add all of these together:
   - its chunk in `docs/TRACE_FORMAT.md`, written first;
   - the `TracedRouter` override;
   - support in `tracefile.check` and `tracefile.replay`;
   - the method in `test_signatures`;
   - `run_traced.py` coverage;
   - the refusal by a major-1 recorder: a plain `ValueError` that says to use `major=2`, raised before anything changes or is written.

   `Recorder(path, major=1)` is the default and must stay byte-identical for the 2-layer router of the reference. New features are recorded only with `major=2` (format 2.0, TRACE_FORMAT section 18).
3. Keep `ref_router.py` unchanged.
4. Every new option or function needs a test. One part has no test of its own today: `rt_novia_rect` is called directly only by `tests/test_search_ml.py`'s scene helper, and otherwise tested through `add_pad` and `block_rect`.
5. Document deviations from the reference in the README's "Deviations" list.
6. Do not add dependencies. The library must stay standard-library Python plus a C99 compiler.
7. The owner's standing policy for any tool or package added to this project: ask the user first, pin an exact version, and do not upgrade by reflex.

## How the dongle uses it

The dongle's board generator, `scripts/gen_pcb.py` in the dongle repository:

- imports the router from a folder named `router` beside the dongle repository, or from `GRIDROUTER_PATH` if that is set;
- builds it with `make_router()`, using its own costs: wrong-way 2.0, diagonal 1.5, via cost 400, up to 600 rip-ups;
- sets `skip_joined_stubs = True`;
- writes the live `novia` grid directly before `snapshot()` to route the CAN wires without vias;
- writes the result with `gridrouter.kicad.emit`;
- records a trace only when `GEN_PCB_TRACE_FILE` is set to an output path (on the dongle's `visual-router` branch): `make_router()` then builds a `TracedRouter`, a `Recorder` is attached, phases are marked and its direct grid writes are noted with `mark`, and `kicad_trace.dump_board` writes the board after placement ("placed") and after the final DRC ("final"). Unset, none of the trace code runs.

It uses none of the newer features, and its output is unchanged by them. It now sees `rip_cycle` warnings on stderr (a `GridrouterWarning`) when its rip-up goes round in circles; that is a report only.

- **Adopting any newer feature makes its traces format 2.0.** Its recorder must then use `Recorder(path, major=2)`, and the viewer cannot open those traces yet.
- **Its direct grid writes conflict with locks and reservations.** On the `visual-router` branch, `protect()` writes a net's code into `hardT` / `hardW` and clears those cells after the call; that can wipe a reservation restored meanwhile, and the next `unlock` or `snapshot()` recomputes a locked net's cells (the snapshot warns, `direct_write`). Before the dongle adopts locks or reservations it should move to `lock` / `unlock` instead of `protect()`, and to `block_vias` and `set_net(net, no_via=True)` instead of writing `novia`.

A change here can change the dongle's board. After any change that affects behaviour, regenerate the dongle board and check it: DRC 0 violations and 0 unconnected, its layout checks pass, and the via count and track length are about the same as before.

## What is untested

- **Linux:** the `.so` build has not been run.
- **Windows:** the build path in `_build_windows()` has not been run. It uses `$CC`, or else the first of `cl`, `gcc` and `clang` on `PATH`, and writes `gridrouter.dll`. Without a 128-bit integer type (MSVC) the C code uses a two-part heap key. That branch has been tested on macOS: the full test suite passes with `GRIDROUTER_CFLAGS="-DRT_NO_INT128 -Werror"`. Re-run that after any change to the heap code. MSVC itself has not been tried.
- **Tracing on Linux and Windows:** the traced library (`load_traced()`) has been built and run only on macOS (Apple Silicon), in Python 3.13 and KiCad 10's Python 3.9.
- Only macOS on Apple Silicon has been used, in Python 3.13 and in KiCad 10's Python 3.9. A smaller test run also passed under Rosetta (x86_64).
- **8 layers:** tested on synthetic boards only; the real boards have 4.
- **Format 2.0 traces** have no viewer support yet: the viewer refuses them with a plain message.
- **The neck test's open band:** a pocket just over the shrink size behind a neck just under `min_neck` may be missed, and slightly wider necks or smaller pockets may be refused (README "The neck test").
- **KA-1** does not meet its target of at most 2 unconnected (16): placement or design limits, pockets at the grid's claim radii, congestion (rip-up cycles, the spent budget), two nets competing at U2, the 5 mm cap on plane drops, and a driver gap (no mask for a partial plane).
- **The KiCad-Python `os._exit` workaround** (above) avoids a crash at exit; it is not a fix.
- **Links:** ban-and-retry can miss a valid link; the pad then fails with the last refusal's reason.
- `rt_novia_rect`, as in rule 4.
- Limits: at most 8192 cells per side, 16 directions, 8 layers, 8 levels and disc radius 255. Path costs must stay below 2^31.
