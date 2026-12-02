"""gridrouter.kicad.emit on an in-memory pcbnew board.

Needs KiCad's Python (pcbnew); skipped elsewhere:
  /Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3 tests/test_kicad_emit.py
"""
import os
import sys
import unittest

from common import gridrouter

try:
    import pcbnew
except ImportError:                     # not KiCad's Python
    pcbnew = None

import gridrouter.kicad  # noqa: E402
from gridrouter.kicad import emit


@unittest.skipIf(pcbnew is None, "pcbnew not available (run with KiCad's Python)")
class Emit(unittest.TestCase):
    def test_emit(self):
        r = gridrouter.Router(120, 80)
        r.add_pad(1, (0,), 2.0, 2.0, 1.8, 1.7, 2.2, 2.3, 0)
        r.add_pad(1, (0,), 9.0, 6.0, 8.8, 5.7, 9.2, 6.3, 0)
        r.snapshot()
        pads = [[2.0, 2.0, (0,), list(r.padcell[1]), "A.1"]]
        pads.append([9.0, 6.0, (0,), [c for c in r.padcell[1] if c[1] % r.NX > 80], "B.1"])
        self.assertEqual(r.route_net(1, "SIG", pads, False, 0), [])
        self.assertEqual(r.failed, [])
        board = pcbnew.BOARD()
        ni = pcbnew.NETINFO_ITEM(board, "SIG")
        board.Add(ni)
        n_seg, n_via = emit(board, r, {"SIG": ni}, {1: "SIG"}, pcbnew, origin=(100.0, 80.0))
        segs, vias = r.routes()
        self.assertEqual((n_seg, n_via), (len(segs), len(vias)))
        tracks = [t for t in board.GetTracks()]
        self.assertEqual(len(tracks), n_seg + n_via)
        t = next(t for t in tracks if t.GetClass() == "PCB_TRACK")
        self.assertEqual(t.GetNetname(), "SIG")
        self.assertAlmostEqual(pcbnew.ToMM(t.GetWidth()), 0.20, places=6)
        x = pcbnew.ToMM(t.GetStart().x)
        self.assertTrue(100.0 <= x <= 112.0, x)

    def four_layer_router(self, **kw):
        """A 4-layer router with one committed path: F.Cu, a via, In1.Cu, a via, In2.Cu, a
        via, B.Cu (each run 5 cells along x)."""
        r = gridrouter.Router(120, 80, **kw)
        nx = r.NX
        # pads at both ends anchor the runs (routes() drops unanchored spurs)
        r.add_pad(1, (0,), 2.0, 4.0, 1.95, 3.95, 2.05, 4.05, 0)
        r.add_pad(1, (3,), 3.6, 4.0, 3.55, 3.95, 3.65, 4.05, 0)
        path = []
        for layer in range(4):
            path += [(layer, 40 * nx + i) for i in range(20 + 4 * layer, 25 + 4 * layer)]
        r.commit(1, path, False, 0)
        return r

    def test_four_layers(self):
        """Layer ids by name (KiCad 10 numbers its copper layers F 0, B 2, In1 4, In2 6), through
        vias from the first to the last copper layer, and a plain error when the board has
        too few copper layers or a layer name is not a copper layer."""
        r = self.four_layer_router(layers=[{}, {}, {}, {}])
        self.assertEqual(r.layer_names, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        board = pcbnew.BOARD()
        board.SetCopperLayerCount(4)
        ni = pcbnew.NETINFO_ITEM(board, "SIG")
        board.Add(ni)
        want = [board.GetLayerID(n) for n in r.layer_names]
        self.assertEqual(want, [pcbnew.F_Cu, pcbnew.In1_Cu, pcbnew.In2_Cu, pcbnew.B_Cu])
        self.assertEqual(gridrouter.kicad.layer_ids(board, r, pcbnew), want)
        n_seg, n_via = emit(board, r, {"SIG": ni}, {1: "SIG"}, pcbnew)
        segs, vias = r.routes()
        self.assertEqual((n_seg, n_via), (len(segs), 3))
        tracks = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK"]
        got = sorted((t.GetLayer(), pcbnew.ToMM(t.GetStart().x), pcbnew.ToMM(t.GetEnd().x))
                     for t in tracks)
        exp = sorted((want[s[0]], s[1], s[3]) for s in segs)
        self.assertEqual([(a, round(b, 6), round(c, 6)) for a, b, c in got],
                         [(a, round(b, 6), round(c, 6)) for a, b, c in exp])
        self.assertEqual(sorted(set(t.GetLayer() for t in tracks)), sorted(want))
        board_vias = [t for t in board.GetTracks() if t.GetClass() == "PCB_VIA"]
        self.assertEqual(len(board_vias), 3)
        for v in board_vias:
            self.assertEqual((v.TopLayer(), v.BottomLayer()), (pcbnew.F_Cu, pcbnew.B_Cu))
            self.assertEqual(v.GetViaType(), pcbnew.VIATYPE_THROUGH)
        # the explicit layers= argument still wins
        board2 = pcbnew.BOARD()
        board2.SetCopperLayerCount(4)
        ni2 = pcbnew.NETINFO_ITEM(board2, "SIG")
        board2.Add(ni2)
        ids = [pcbnew.B_Cu, pcbnew.In2_Cu, pcbnew.In1_Cu, pcbnew.F_Cu]
        emit(board2, r, {"SIG": ni2}, {1: "SIG"}, pcbnew, layers=ids)
        self.assertEqual(sorted(set(t.GetLayer() for t in board2.GetTracks()
                                    if t.GetClass() == "PCB_TRACK")), sorted(ids))
        # too few copper layers: a plain error, nothing added
        small = pcbnew.BOARD()
        ni3 = pcbnew.NETINFO_ITEM(small, "SIG")
        small.Add(ni3)
        with self.assertRaises(ValueError) as cm:
            emit(small, r, {"SIG": ni3}, {1: "SIG"}, pcbnew)
        self.assertIn("2 copper layers", str(cm.exception))
        self.assertEqual(len(list(small.GetTracks())), 0)
        # a name that is not a copper layer
        bad = self.four_layer_router(layers=[{}, {"name": "F.Silkscreen"}, {"name": "Foo.Cu"}, {}])
        with self.assertRaises(ValueError) as cm:
            emit(board, bad, {"SIG": ni}, {1: "SIG"}, pcbnew)
        self.assertIn("F.Silkscreen", str(cm.exception))
        # custom names of copper layers map by name
        odd = self.four_layer_router(layers=[{}, {"name": "In2.Cu"}, {"name": "In1.Cu"}, {}])
        self.assertEqual(gridrouter.kicad.layer_ids(board, odd, pcbnew),
                         [pcbnew.F_Cu, pcbnew.In2_Cu, pcbnew.In1_Cu, pcbnew.B_Cu])
        # an inner layer the board does not have
        six = self.four_layer_router(layers=[{}, {"name": "In3.Cu"}, {}, {}])
        with self.assertRaises(ValueError) as cm:
            gridrouter.kicad.layer_ids(board, six, pcbnew)
        self.assertIn("In3.Cu", str(cm.exception))


if __name__ == "__main__":
    _res = unittest.main(verbosity=2, exit=False).result
    # pcbnew's SWIG objects can crash KiCad's Python in its final garbage collection
    # (SIGSEGV in Py_FinalizeEx after the work is done): flush and leave without it
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if _res.wasSuccessful() else 1)
