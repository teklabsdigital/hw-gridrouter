"""kicad_trace.flatten_stackup and the stackup that dump_board writes (RQ-9).  No pcbnew:
the board is a stand-in with no layers or items, so only the header and stackup
are written."""
import math
import unittest
from types import SimpleNamespace

import common  # noqa: F401  (puts the repository on sys.path)
from gridrouter import tracefile as tf
from gridrouter.kicad_trace import board_writer, dump_board, flatten_stackup

# The dongle's flat stackup (2-layer board).
FLAT = [("F.Cu", 0.035), ("core", 1.51, 4.5), ("B.Cu", 0.035)]

# KA-7 fixture: the 4-layer stackup with nested dielectrics, as a board generator wrote it
# (JLC04101H-3313A).  dump_board raised TypeError on it before flatten_stackup.
STACKUP = [("F.Cu", 0.035), ("prepreg", [("3313 RC57%", 0.107, 4.1), ("1080 RC67%", 0.0764, 3.91)]),
           ("In1.Cu", 0.0152), ("core", [("Core 0.5mm H/HOZ", 0.5, 4.6)]), ("In2.Cu", 0.0152),
           ("prepreg", [("1080 RC67%", 0.0764, 3.91), ("3313 RC57%", 0.107, 4.1)]), ("B.Cu", 0.035)]


class _Empty:
    def __init__(self, items=()):
        self.items = list(items)

    def Seq(self):
        return self.items

    def keys(self):
        return []


class FakeBoard:
    """Just enough of a pcbnew BOARD for kicad_trace: no layers, nets or items."""

    def GetDesignSettings(self):
        return SimpleNamespace(m_MaxError=5000, GetBoardThickness=lambda: 1.0e6)

    def GetEnabledLayers(self):
        return _Empty()

    def GetNetInfo(self):
        return SimpleNamespace(NetsByNetcode=lambda: _Empty())

    def GetDrawings(self):
        return []

    GetFootprints = Zones = GetTracks = GetDrawings


PCBNEW = SimpleNamespace(F_Paste=1, B_Paste=2, F_Mask=3, B_Mask=4, Edge_Cuts=5,
                         SHAPE_POLY_SET=lambda *a: None)


class FakeRecorder:
    def __init__(self):
        self.payloads = []

    def board(self, payload):
        self.payloads.append(bytes(payload))


def old_payload(stackup):
    """The payload as dump_board wrote it before flatten_stackup: each item as given."""
    bw = tf.BoardWriter("placed", 1.0, (0, 0))
    for item in stackup:
        bw.stackup_item(item[0], item[1], item[2] if len(item) > 2 else None)
    return bw.payload()


class Flatten(unittest.TestCase):
    def test_flat_passes_through(self):
        out = flatten_stackup(FLAT)
        self.assertEqual(out, FLAT)
        self.assertTrue(all(a is b for a, b in zip(out, FLAT)))
        self.assertEqual(flatten_stackup(None), [])
        self.assertEqual(flatten_stackup([]), [])
        self.assertEqual(flatten_stackup([["F.Cu", 0.035, None]]), [["F.Cu", 0.035, None]])

    def test_nested(self):
        self.assertEqual(flatten_stackup(STACKUP), [
            ("F.Cu", 0.035), ("prepreg 3313 RC57%", 0.107, 4.1), ("prepreg 1080 RC67%", 0.0764, 3.91),
            ("In1.Cu", 0.0152), ("core Core 0.5mm H/HOZ", 0.5, 4.6), ("In2.Cu", 0.0152),
            ("prepreg 1080 RC67%", 0.0764, 3.91), ("prepreg 3313 RC57%", 0.107, 4.1), ("B.Cu", 0.035)])
        # the dongle's own flattening (gen_pcb.py trace_board), for comparison
        flat = []
        for name, th in STACKUP:
            if isinstance(th, (list, tuple)):
                flat.extend(("%s %s" % (name, sub), t, er) for sub, t, er in th)
            else:
                flat.append((name, th))
        self.assertEqual(flatten_stackup(STACKUP), flat)
        self.assertEqual(flatten_stackup([("d", [("a", 0.1)])]), [("d a", 0.1)])

    def test_malformed(self):
        bad = [
            "F.Cu",                                         # not a list
            [("F.Cu",)],                                    # too short
            [("F.Cu", 0.035, 4.5, 1)],                      # too long
            [("F.Cu", "0.035")],                            # thickness not a number
            [("F.Cu", None)],
            [("F.Cu", True)],
            [("F.Cu", float("nan"))],
            [("F.Cu", -0.035)],
            [("core", 1.5, "4.5")],                         # er not a number
            [(3, 0.035)],                                   # name not a string
            ["F.Cu"],                                       # item not a sequence
            [("prepreg", [])],                              # no sub-layers
            [("prepreg", [("a", 0.1, 4.1)], 4.1)],          # er on the dielectric itself
            [("prepreg", [("a", 0.1, 4.1, 1)])],            # sub-layer too long
            [("prepreg", [("a",)])],                        # sub-layer too short
            [("prepreg", [(1, 0.1, 4.1)])],                 # sub-layer name not a string
            [("prepreg", [("a", [0.1], 4.1)])],             # sub-layer thickness a list
            [("prepreg", [("a", 0.1, float("inf"))])],
            [("prepreg", ["a"])],
        ]
        for st in bad:
            with self.assertRaises(ValueError, msg=repr(st)) as cm:
                flatten_stackup(st)
            if isinstance(st, list) and st:
                self.assertIn("stackup item 0", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            flatten_stackup(STACKUP[:3] + [("core", [("Core", "0.5", 4.6)])])
        self.assertIn("stackup item 3", str(cm.exception))
        self.assertIn("sub-layer 0", str(cm.exception))


class DumpBoard(unittest.TestCase):
    def test_flat_is_byte_identical(self):
        bw, _ = board_writer(FakeBoard(), PCBNEW, "placed", stackup=FLAT)
        self.assertEqual(bw.payload(), old_payload(FLAT))
        rec = FakeRecorder()
        st = dump_board(rec, FakeBoard(), PCBNEW, "placed", stackup=FLAT)
        self.assertEqual(rec.payloads, [old_payload(FLAT)])
        self.assertEqual(st["bytes"], len(rec.payloads[0]))

    def test_nested_is_written(self):
        rec = FakeRecorder()
        dump_board(rec, FakeBoard(), PCBNEW, "placed", stackup=STACKUP)
        self.assertEqual(rec.payloads, [old_payload(flatten_stackup(STACKUP))])
        bw, _ = board_writer(FakeBoard(), PCBNEW, "placed", stackup=STACKUP)
        self.assertEqual([s[2] for s in bw.stackup], [s[0] for s in flatten_stackup(STACKUP)])
        self.assertEqual(bw.stackup[1][:2], (0.107, 4.1))
        self.assertTrue(math.isnan(bw.stackup[0][1]))

    def test_malformed_writes_nothing(self):
        rec = FakeRecorder()
        with self.assertRaises(ValueError):
            dump_board(rec, FakeBoard(), PCBNEW, "placed", stackup=[("core", ["1.5"])])
        self.assertEqual(rec.payloads, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
