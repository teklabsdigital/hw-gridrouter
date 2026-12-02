"""Optional helper: write a Router's result into a pcbnew BOARD.

The pcbnew module is passed in by the caller; gridrouter itself never imports
it, so the router runs (and is tested) in any Python.
"""


def layer_ids(board, router, pcbnew):
    """KiCad layer id of each router layer, found by name (router.layer_names: F.Cu, In1.Cu ..,
    B.Cu by default).  Ids are looked up, never computed: KiCad 10 renumbered the copper
    layers.  Raises ValueError if a name is not a copper layer of the board, or the board has
    fewer copper layers than the router."""
    names = list(getattr(router, "layer_names", None) or ("F.Cu", "B.Cu"))
    count = board.GetCopperLayerCount()
    if count < len(names):
        raise ValueError("the board has %d copper layers, the router %d (%s)"
                         % (count, len(names), ", ".join(names)))
    out = []
    for k, name in enumerate(names):
        lid = board.GetLayerID(name)
        if lid is None or lid < 0:          # not a name the board knows: pcbnew's own constant
            lid = getattr(pcbnew, str(name).replace(".", "_"), -1)
        if not isinstance(lid, int) or lid < 0 or not pcbnew.IsCopperLayer(lid):
            raise ValueError("router layer %d is named %r, which is not a KiCad copper layer"
                             % (k, name))
        if not board.IsLayerEnabled(lid):
            raise ValueError("router layer %d (%s) is not a copper layer of the board (it has "
                             "%d copper layers)" % (k, name, count))
        out.append(lid)
    return out


def emit(board, router, netinfo, names, pcbnew, origin=(0.0, 0.0), via_dia=0.60,
         via_drill=0.30, layers=None):
    """Add router.routes() to board as PCB_TRACK / PCB_VIA objects.

    netinfo: {net name: NETINFO_ITEM}; names: {net number: net name};
    origin: board position of grid cell (0, 0) in mm (gen_pcb.py: (OX, OY));
    layers: KiCad layer id of each router layer.  Default: (pcbnew.F_Cu, pcbnew.B_Cu) for
    the 2-layer router with the default names (as before), else layer_ids() (by name).
    Vias are through vias from the first router layer's KiCad layer to the last one's,
    via_dia / via_drill mm, or the size of the via's class for a router with a class table
    (routes(sizes=True)).
    Returns (number of segments, number of vias) like the reference emit().
    """
    MM = pcbnew.FromMM
    ox, oy = origin
    if layers:
        layer_id = layers
    elif list(getattr(router, "layer_names", ("F.Cu", "B.Cu"))) == ["F.Cu", "B.Cu"]:
        layer_id = (pcbnew.F_Cu, pcbnew.B_Cu)
    else:
        layer_id = layer_ids(board, router, pcbnew)

    def pt(x, y):
        return pcbnew.VECTOR2I(MM(ox + x), MM(oy + y))
    try:
        segs, vias = router.routes(sizes=True)
    except TypeError:                       # a router whose routes() takes no sizes argument
        segs, vias = router.routes()
    for layer, x0, y0, x1, y1, w, net in segs:
        t = pcbnew.PCB_TRACK(board)
        t.SetStart(pt(x0, y0))
        t.SetEnd(pt(x1, y1))
        t.SetWidth(MM(w))
        t.SetLayer(layer_id[layer])
        t.SetNet(netinfo[names[net]])
        board.Add(t)
    for via in vias:
        x, y, net = via[:3]
        dia, drill = (via[3], via[4]) if len(via) >= 5 else (None, None)
        dia = via_dia if dia is None else dia
        drill = via_drill if drill is None else drill
        v = pcbnew.PCB_VIA(board)
        v.SetViaType(pcbnew.VIATYPE_THROUGH)
        v.SetPosition(pt(x, y))
        v.SetLayerPair(layer_id[0], layer_id[-1])
        v.SetDrill(MM(drill))
        v.SetWidth(layer_id[0], MM(dia))
        v.SetNet(netinfo[names[net]])
        board.Add(v)
    return len(segs), len(vias)
