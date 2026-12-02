# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""The oracle suites again with every search through rt_search_ml (GRIDROUTER_FORCE_ML=1).

rt_search (2 layers) and rt_search_ml (any number of layers, all new search features) are
two copies of the same A*.  This file is the standing guard against them drifting apart:
test_search.py, test_ripup.py, test_trace.py and test_netopts.py run, each in its own
Python, with
GRIDROUTER_FORCE_ML=1, which makes every Router (and TracedRouter) send search() through
rt_search_ml with the legacy settings.  So the general search, including its copy of the
trace hook, must give the oracle's paths, costs, new_via flags, expanded-state counts and
traces, and the same rip-up runs.

Nothing in those files is excluded.  test_trace.py's library tests (Library) do not depend
on which search runs; they check the traced library's build and naming, and still pass.
test_netopts.py's Legacy.test_rt_search_when_nothing_is_set is about rt_search itself and
skips itself under the variable.

The first test checks that the variable does what it says: with it, a Router's search()
never calls rt_search; without it, it never calls rt_search_ml.

Run: python3 tests/test_force_ml.py   (GRIDROUTER_TEST_SCALE=0.2 for a quick run)
"""
import os
import subprocess
import sys
import unittest

from common import gridrouter

HERE = os.path.dirname(os.path.abspath(__file__))


class CallSpy:
    """Stands in for a router's library: counts rt_search / rt_search_ml calls."""

    def __init__(self, L):
        self.L = L
        self.calls = {"rt_search": 0, "rt_search_ml": 0}

    def __getattr__(self, name):
        f = getattr(self.L, name)
        if name in self.calls:
            def call(*a):
                self.calls[name] += 1
                return f(*a)
            return call
        return f


class ForceMl(unittest.TestCase):
    def test_switch(self):
        saved = os.environ.get("GRIDROUTER_FORCE_ML")
        try:
            for value, want in ((None, False), ("0", False), ("1", True)):
                if value is None:
                    os.environ.pop("GRIDROUTER_FORCE_ML", None)
                else:
                    os.environ["GRIDROUTER_FORCE_ML"] = value
                r = gridrouter.Router(30, 20, 0.1)
                self.assertIs(r._force_ml, want, value)
                spy = r._L = CallSpy(r._L)
                res = r.search(1, {(0, 5 * 30 + 5)}, {(1, 12 * 30 + 20)}, False, goal=(20, 12))
                self.assertIsNotNone(res[0])
                self.assertEqual(spy.calls, {"rt_search": 0 if want else 1,
                                             "rt_search_ml": 1 if want else 0}, value)
                r._L = spy.L
        finally:
            if saved is None:
                os.environ.pop("GRIDROUTER_FORCE_ML", None)
            else:
                os.environ["GRIDROUTER_FORCE_ML"] = saved

    def run_file(self, name):
        env = dict(os.environ, GRIDROUTER_FORCE_ML="1")
        res = subprocess.run([sys.executable, os.path.join(HERE, name)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True, encoding="utf-8", errors="replace")
        tail = res.stdout.strip().splitlines()[-8:]
        print("\n  %s (GRIDROUTER_FORCE_ML=1): exit %d\n    %s"
              % (name, res.returncode, "\n    ".join(tail)), flush=True)
        self.assertEqual(res.returncode, 0, "%s failed with GRIDROUTER_FORCE_ML=1:\n%s"
                         % (name, res.stdout[-6000:]))

    def test_search(self):
        self.run_file("test_search.py")

    def test_ripup(self):
        self.run_file("test_ripup.py")

    def test_trace(self):
        self.run_file("test_trace.py")

    def test_netopts(self):
        self.run_file("test_netopts.py")


if __name__ == "__main__":
    prog = unittest.main(exit=False, verbosity=2)
    raise SystemExit(0 if prog.result.wasSuccessful() else 1)
