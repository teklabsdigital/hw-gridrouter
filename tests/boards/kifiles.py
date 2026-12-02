# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Trevor Attema, Teklabs Digital

"""KiCad files read as text, with the standard library only (no pcbnew): a small
s-expression parser, the net classes of a .kicad_pro, the rules of a .kicad_dru folded
into a per-net class table, the copper of a .kicad_pcb as a comparable set, and the
pads of a netlist.  Used by the board driver (driver.py) and the KA tests."""
import fnmatch
import json
import math
import re

_TOK = re.compile(r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))')


def parse(text):
    """The s-expression as nested lists; strings unquoted, atoms kept as text."""
    stack, cur = [], []
    pos, n = 0, len(text)
    while pos < n:
        m = _TOK.match(text, pos)
        if not m:
            if text[pos:].strip():
                raise ValueError("bad s-expression at offset %d" % pos)
            break
        pos = m.end()
        if m.group(1):
            stack.append(cur)
            cur = []
        elif m.group(2):
            done, cur = cur, stack.pop()
            cur.append(done)
        elif m.group(3) is not None:
            cur.append(m.group(3).replace('\\"', '"').replace("\\\\", "\\"))
        elif m.group(4) is not None:
            cur.append(m.group(4))
    return cur


def field(item, key):
    for x in item[1:]:
        if isinstance(x, list) and x and x[0] == key:
            return x
    return None


def fields(item, key):
    return [x for x in item[1:] if isinstance(x, list) and x and x[0] == key]


def nm(v):
    return int(round(float(v) * 1e6))


def _mm(text):
    return float(str(text).replace("mm", ""))


# ---------------------------------------------------------------- .kicad_pro

def read_project(path):
    """{"classes": {name: {track, clearance, via_dia, via_drill}}, "assign": {net: class},
    "patterns": [(pattern, class)], "rules": {...board minimums...}} from a .kicad_pro."""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    ns = d.get("net_settings", {})
    classes = {}
    for c in ns.get("classes", []):
        classes[c["name"]] = {"track": float(c.get("track_width", 0.0)),
                              "clearance": float(c.get("clearance", 0.0)),
                              "via_dia": float(c.get("via_diameter", 0.0)),
                              "via_drill": float(c.get("via_drill", 0.0))}
    assign = ns.get("netclass_assignments") or {}
    if isinstance(assign, list):            # older form: [{"net": ..., "netclass": ...}]
        assign = {a.get("net"): a.get("netclass") for a in assign}
    patterns = [(p["pattern"], p["netclass"]) for p in ns.get("netclass_patterns", []) or []]
    rules = d.get("board", {}).get("design_settings", {}).get("rules", {})
    return {"classes": classes, "assign": dict(assign), "patterns": patterns, "rules": dict(rules)}


def net_class(project, net):
    """The net class KiCad gives a net: an explicit assignment, else the first matching
    pattern, else Default."""
    a = project["assign"].get(net)
    if a:
        return a[0] if isinstance(a, list) else a
    for pat, cls in project["patterns"]:
        if pat == net or fnmatch.fnmatchcase(net, pat):
            return cls
    return "Default"


# ---------------------------------------------------------------- .kicad_dru

_COND_TOK = re.compile(r"\s*(?:(\|\||&&|==|!=|\(|\)|!)|'([^']*)'|([A-Za-z_][A-Za-z0-9_.]*))")


class _Unknown(Exception):
    """A condition term this reader does not evaluate (B.*, areas, footprints, ...)."""


def _cond_tokens(text):
    out, pos = [], 0
    while pos < len(text):
        m = _COND_TOK.match(text, pos)
        if not m:
            if text[pos:].strip():
                raise _Unknown(text[pos:pos + 20])
            break
        pos = m.end()
        if m.group(1):
            out.append(m.group(1))
        elif m.group(2) is not None:
            out.append(("str", m.group(2)))
        else:
            out.append(("id", m.group(3)))
    return out


def eval_condition(text, net, cls, kind="track"):
    """Truth of a DRU condition for an item of type kind ("track", "via", "pad", "zone") on
    net of class cls.  Only A.Type, A.NetName and A.hasNetclass() terms, joined by ||, &&,
    ! and parentheses, are understood; anything else raises _Unknown (the rule is then not
    a per-net rule and the router does not see it; DRC still checks it)."""
    toks = _cond_tokens(text)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        t = peek()
        pos[0] += 1
        return t

    def atom():
        t = take()
        if t == "(":
            v = expr()
            if take() != ")":
                raise _Unknown("parenthesis")
            return v
        if t == "!":
            return not atom()
        if isinstance(t, tuple) and t[0] == "id":
            name = t[1]
            if name == "A.hasNetclass":
                if take() != "(":
                    raise _Unknown(name)
                arg = take()
                if take() != ")" or not (isinstance(arg, tuple) and arg[0] == "str"):
                    raise _Unknown(name)
                return cls == arg[1]
            if name in ("A.Type", "A.NetName"):
                op = take()
                val = take()
                if op not in ("==", "!=") or not (isinstance(val, tuple) and val[0] == "str"):
                    raise _Unknown(name)
                have = kind if name == "A.Type" else net
                return (have == val[1]) == (op == "==")
            raise _Unknown(name)
        raise _Unknown(repr(t))

    def conj():
        v = atom()
        while peek() == "&&":
            take()
            w = atom()
            v = v and w
        return v

    def expr():
        v = conj()
        while peek() == "||":
            take()
            w = conj()
            v = v or w
        return v

    v = expr()
    if pos[0] != len(toks):
        raise _Unknown("trailing")
    return v


def read_dru(path):
    """The rules of a .kicad_dru: [{"name", "condition" (or None), "severity", "layer",
    "constraints": [(kind, {"min"/"max"/"opt": mm})]}] in file order."""
    with open(path, encoding="utf-8") as f:
        text = "\n".join(l for l in f.read().splitlines() if not l.lstrip().startswith("#"))
    rules = []
    for rule in parse(text):
        if not (isinstance(rule, list) and rule and rule[0] == "rule"):
            continue
        cond = field(rule, "condition")
        sev = field(rule, "severity")
        layer = field(rule, "layer")
        cons = []
        for c in fields(rule, "constraint"):
            lim = {}
            for x in c[2:]:
                if isinstance(x, list) and len(x) > 1 and x[0] in ("min", "max", "opt"):
                    lim[x[0]] = _mm(x[1])
            cons.append((c[1], lim))
        rules.append({"name": rule[1], "condition": cond[1] if cond else None,
                      "severity": sev[1] if sev else "error", "layer": layer[1] if layer else None,
                      "constraints": cons})
    return rules


def per_net(rules, nets, classes_of, kind, constraint, bound):
    """{net: (value, rule name)} of the per-net rules of one constraint kind (KiCad applies
    the last matching rule of a kind, so a later rule wins).  A rule with no condition
    applies to every net.  Rules whose condition this reader cannot evaluate are skipped
    and returned in the second value."""
    out, skipped = {}, []
    for rule in rules:
        hits = [(c, lim[bound]) for c, lim in rule["constraints"] if c == constraint and bound in lim]
        if not hits:
            continue
        for net in nets:
            try:
                ok = True if rule["condition"] is None else \
                    eval_condition(rule["condition"], net, classes_of(net), kind)
            except _Unknown:
                if rule["name"] not in skipped:
                    skipped.append(rule["name"])
                break
            if ok:
                out[net] = (hits[-1][1], rule["name"])
    return out, skipped


def class_table(project, rules, nets):
    """The per-net class table: each net's net class with the rule file's per-net track
    width rules folded in.  Returns (table, per_net, notes):

      table:   {folded class: {"class", "rule", "track", "min_width", "clearance", "via_dia",
                "via_drill", "nets": [...]}}
      per_net: {net: folded class}

    A net keeps its net class's track width unless a track_width rule asks for more (then
    that minimum is its width).  min_width is the narrowest track DRC accepts on the net:
    the rule's minimum, else the board's.  clearance is the class clearance raised by any
    per-net clearance rule and by the board minimum."""
    classes_of = lambda n: net_class(project, n)
    board_min_w = float(project["rules"].get("min_track_width", 0.0))
    board_min_c = float(project["rules"].get("min_clearance", 0.0))
    width, skipped_w = per_net(rules, nets, classes_of, "track", "track_width", "min")
    clear, skipped_c = per_net(rules, nets, classes_of, "track", "clearance", "min")
    # a width rule with no condition (or one on every track) is the board floor, not a class
    floor = [r["name"] for r in rules if r["condition"] in (None, "A.Type == 'track'") and
             any(c == "track_width" for c, _ in r["constraints"])]
    table, of = {}, {}
    for net in sorted(nets):
        cname = classes_of(net)
        c = project["classes"].get(cname) or project["classes"].get("Default") or \
            {"track": 0.0, "clearance": 0.0, "via_dia": 0.0, "via_drill": 0.0}
        w_rule = width.get(net)
        rule = w_rule[1] if w_rule and w_rule[1] not in floor else None
        min_w = w_rule[0] if w_rule else board_min_w
        cl = max(c["clearance"], board_min_c, clear[net][0] if net in clear else 0.0)
        key = cname if rule is None else "%s + %s" % (cname, rule)
        row = table.setdefault(key, {"class": cname, "rule": rule,
                                     "track": max(c["track"], min_w if rule else 0.0),
                                     "min_width": min_w, "clearance": cl,
                                     "via_dia": c["via_dia"], "via_drill": c["via_drill"], "nets": []})
        row["clearance"] = max(row["clearance"], cl)
        row["nets"].append(net)
        of[net] = key
    notes = ["rule file: not per-net, not seen by the router (DRC checks it): %s" % n
             for n in skipped_w + [s for s in skipped_c if s not in skipped_w]]
    return table, of, notes


def no_via_nets(rules, nets, classes_of):
    got, _ = per_net(rules, nets, classes_of, "via", "via_count", "max")
    return sorted(n for n, (v, _) in got.items() if v == 0)


def max_lengths(rules, nets, classes_of):
    got, _ = per_net(rules, nets, classes_of, "track", "length", "max")
    return {n: v for n, (v, _) in got.items()}


# ---------------------------------------------------------------- .kicad_pcb and netlists

def board_copper(path):
    """{"tracks", "arcs", "vias"} of a .kicad_pcb, each a sorted list (a multiset) in nm:
    track [layer, [x0, y0], [x1, y1], width, net] with sorted ends, arc [layer, a, mid, b,
    width, net], via [[x, y], size, drill, layers, net]."""
    with open(path, encoding="utf-8") as f:
        root = parse(f.read())[0]
    nets = {}
    for x in root[1:]:
        if isinstance(x, list) and x and x[0] == "net" and len(x) >= 3:
            nets[x[1]] = x[2]

    def net(item):
        f = field(item, "net")
        if not f or len(f) < 2:
            return ""
        return nets.get(f[1], f[1]) if len(f) == 2 else f[2]

    def xy(item, key):
        f = field(item, key)
        return [nm(f[1]), nm(f[2])]
    tracks, arcs, vias = [], [], []
    for x in root[1:]:
        if not isinstance(x, list) or not x:
            continue
        if x[0] == "segment":
            a, b = sorted([xy(x, "start"), xy(x, "end")])
            tracks.append([field(x, "layer")[1], a, b, nm(field(x, "width")[1]), net(x)])
        elif x[0] == "arc":
            a, b = sorted([xy(x, "start"), xy(x, "end")])
            arcs.append([field(x, "layer")[1], a, xy(x, "mid"), b, nm(field(x, "width")[1]), net(x)])
        elif x[0] == "via":
            d = field(x, "drill")
            vias.append([xy(x, "at"), nm(field(x, "size")[1]), nm(d[1]) if d else None,
                         list(field(x, "layers")[1:]), net(x)])
    return {"tracks": sorted(tracks), "arcs": sorted(arcs), "vias": sorted(vias)}


def copper_diff(a, b, limit=10):
    """Lines describing how two board_copper() sets differ (empty when equal)."""
    from collections import Counter
    out = []
    for k in ("tracks", "arcs", "vias"):
        ca = Counter(json.dumps(v) for v in a.get(k, []))
        cb = Counter(json.dumps(v) for v in b.get(k, []))
        if ca == cb:
            continue
        only_a, only_b = sorted((ca - cb).elements()), sorted((cb - ca).elements())
        out.append("%s: %d against %d; %d only in the first, %d only in the second"
                   % (k, sum(ca.values()), sum(cb.values()), len(only_a), len(only_b)))
        out += ["  - " + v for v in only_a[:limit]] + ["  + " + v for v in only_b[:limit]]
    return out


def _node_end(text, i):
    """Index just past the s-expression that starts at text[i] == '('."""
    depth, n, q = 0, len(text), False
    while i < n:
        c = text[i]
        if q:
            if c == "\\":
                i += 1
            elif c == '"':
                q = False
        elif c == '"':
            q = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unbalanced s-expression")


def strip_copper(path):
    """Remove every top-level (segment ...), (arc ...) and (via ...) from a .kicad_pcb (in
    place); returns how many were removed."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    out, pos, removed = [], 0, 0
    for m in re.finditer(r"\n\t\((?:segment|arc|via)\b", text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        pos = _node_end(text, m.start() + 2)
        removed += 1
    out.append(text[pos:])
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(out))
    return removed


def board_parts(path):
    """({ref: footprint name}, {(ref, pad): net}) of a .kicad_pcb."""
    with open(path, encoding="utf-8") as f:
        root = parse(f.read())[0]
    fps, pads = {}, {}
    for x in root[1:]:
        if not (isinstance(x, list) and x and x[0] == "footprint"):
            continue
        ref = None
        for y in fields(x, "property"):
            if y[1] == "Reference":
                ref = y[2]
        if ref is None:
            fr = field(x, "fp_text")
            ref = fr[2] if fr and fr[1] == "reference" else "?"
        fps[ref] = x[1].split(":")[-1]
        for y in fields(x, "pad"):
            n = field(y, "net")
            if n:
                pads[(ref, y[1])] = n[-1]
    return fps, pads


def netlist_parts(path):
    """({ref: footprint name}, {(ref, pin): net}) of a KiCad netlist (.net)."""
    with open(path, encoding="utf-8") as f:
        root = parse(f.read())[0]
    fps, pads = {}, {}
    for c in (field(root, "components") or [])[1:]:
        fp = field(c, "footprint")
        fps[field(c, "ref")[1]] = fp[1].split(":")[-1] if fp else ""
    for n in (field(root, "nets") or [])[1:]:
        name = field(n, "name")[1]
        for node in fields(n, "node"):
            pads[(field(node, "ref")[1], field(node, "pin")[1])] = name
    return fps, pads


def netlist_matches(board_path, netlist_path):
    """Differences between a board's footprints / pad nets and a netlist's (empty: the board
    was made from that netlist).  Netlist pins on no net ("unconnected-...") are ignored."""
    bf, bp = board_parts(board_path)
    nf, np_ = netlist_parts(netlist_path)
    out = ["footprint of %s: board %s, netlist %s" % (r, bf.get(r), nf.get(r))
           for r in sorted(set(bf) | set(nf)) if bf.get(r) != nf.get(r)]
    out += ["net of %s.%s: board %s, netlist %s" % (k[0], k[1], bp.get(k), np_.get(k))
            for k in sorted(set(bp) | set(np_))
            if bp.get(k) != np_.get(k) and not (np_.get(k) or "").startswith("unconnected-")]
    return out


def mm_round(v, nd=3):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(v, nd)
