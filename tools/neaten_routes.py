#!/usr/bin/env python3
"""Re-lay every trace for neatness, and write tools/routes.json.

    python3 tools/neaten_routes.py              # a minute or two
    TRY=5 OUT=/tmp/r5.json python3 tools/neaten_routes.py

It needs numpy and gcc.

The router in gen_pcb_smd.py wants the shortest wire, so it bends whenever
that saves a hair.  This charges for what the eye objects to as well: bends,
vias, crowding, and wandering against the grain of a layer.

All nets are routed at once.  Two nets may share a spot at first, at a price
that rises each round until no two do (negotiated congestion).  Then each net
is lifted and laid again on the finished board while that still helps.

gen_pcb_smd.py uses the result for as long as the pads, nets and labels it
was made for are unchanged, and verifies it like any other routing.
"""

import contextlib
import ctypes
import io
import json
import math
import os
import random
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
GEN = os.path.join(HERE, "gen_pcb_smd.py")
OUT = os.environ.get("OUT", os.path.join(HERE, "routes.json"))
# 9 is the committed board.
TRY = int(os.environ.get("TRY", 9))

STEP = 0.5                   # grid, in units of 0.254 mm
SPARE = 0.06                 # clearance beyond the rule, for rounding
# Costs, in units of trace length.
BEND = float(os.environ.get("BEND", 5.0))        # one 45-degree bend
CORNER = float(os.environ.get("CORNER", 7.0))    # one square one
VIA = float(os.environ.get("VIA", 26.0))
CROWD = float(os.environ.get("CROWD", 0.35))     # per unit run this close:
ROOM = 1.4                                       # beyond the clearance rule
GRAIN = float(os.environ.get("GRAIN", 2.2))     # level run on an upright layer
DIAG = float(os.environ.get("DIAG", 1.9))        # slanting run, per unit length
UNDER = float(os.environ.get("UNDER", 2.0))      # top layer, between a part's pads
OFF = float(os.environ.get("OFF", 1.0))          # crossing a pad off its centre lines
PADVIA = 400.0               # a via in a solder pad steals its solder
TEE = 3.0                    # joining a trace part way along
# The high-impedance nodes: length matters more there than looks.
SHORT = dict.fromkeys(("N160_280", "N530_100", "N950_300", "N1400_300",
                       "N530_700", "N950_900", "N1400_900", "N1680_900"), 3.0)


def load():
    os.environ.update(SWEEP="1", PLANE_PREFILTER="0", ROUTE_NONE="1")
    g = {"__name__": "neaten", "__file__": GEN}
    sys.path.insert(0, HERE)
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            exec(compile(open(GEN).read(), GEN, "exec"), g)
        except SystemExit:
            pass
    return g


def library():
    src, so = os.path.join(HERE, "neaten.c"), os.path.join(HERE, "_neaten.so")
    if not os.path.exists(so) or os.path.getmtime(so) < os.path.getmtime(src):
        subprocess.run(["gcc", "-O3", "-shared", "-fPIC", "-o", so, src],
                       check=True)
    fn = ctypes.CDLL(so).neat_route
    u8 = np.ctypeslib.ndpointer(np.uint8, flags="C")
    i32 = np.ctypeslib.ndpointer(np.int32, flags="C")
    f32 = np.ctypeslib.ndpointer(np.float32, flags="C")
    i, d = ctypes.c_int, ctypes.c_double
    fn.argtypes = [i, i, i, u8, f32, u8, f32, i32, f32, i, u8, i32, i32,
                   d, d, d, d, d, d, i32, i, ctypes.POINTER(d)]
    return fn


class Board:
    def __init__(self, g):
        self.g, self.fn = g, library()
        self.layers = [g["TOP"], g["INNER2"], g["BOT"]]
        self.NL = 3
        self.NX = int(g["BW"] / STEP) + 1
        self.NY = int(g["BH"] / STEP) + 1
        self.width = g["net_width"]
        self.CLEAR = g["CLEAR"] + SPARE
        self.drill = g["VIA_DRILL"] + g["MIN_HOLE_GAP"] + 0.01
        self.vr = g["VIA_PAD"] / 2
        shape = (self.NL, self.NY, self.NX)
        self.widths = sorted({g["SIG_W"], g["PWR_W"]})
        # Counts of what covers a cell, so a thing can be lifted off again.
        # `fix`: pads, labels, holes.  `net`: laid traces and vias.
        self.fix = {w: np.zeros(shape, np.int16) for w in self.widths}
        self.net = {w: np.zeros(shape, np.int16) for w in self.widths}
        self.near = np.zeros(shape, np.int16)
        self.vfix = np.zeros(shape[1:], np.int16)
        self.vnet = np.zeros(shape[1:], np.int16)
        self.holes = np.zeros(shape[1:], np.int16)
        self.under = np.zeros(shape, np.float32)
        self.inpad = np.zeros(shape[1:], np.int16)
        self.hist = np.zeros(shape, np.float32)
        self.vhist = np.zeros(shape[1:], np.float32)
        self.pads = {}
        self.laid = {}               # net -> list of cell paths
        self.price = {}
        self.fixed()

    # -- stamping ----------------------------------------------------------
    def patch(self, kind, geo, r):
        """Cells within r of a rectangle, segment or point."""
        if kind == "rect":
            x0, y0, x1, y1 = geo
        elif kind == "seg":
            (ax, ay), (bx, by) = geo
            x0, x1 = min(ax, bx), max(ax, bx)
            y0, y1 = min(ay, by), max(ay, by)
        else:
            x0 = x1 = geo[0]
            y0 = y1 = geo[1]
        a = max(0, int((x0 - r) / STEP))
        b = max(0, int((y0 - r) / STEP))
        c = min(self.NX, int((x1 + r) / STEP) + 2)
        d = min(self.NY, int((y1 + r) / STEP) + 2)
        X = np.arange(a, c)[None, :] * STEP
        Y = np.arange(b, d)[:, None] * STEP
        if kind == "seg":
            dx, dy = bx - ax, by - ay
            n = dx * dx + dy * dy
            t = np.clip(((X - ax) * dx + (Y - ay) * dy) / n, 0, 1) if n else 0
            D = np.hypot(X - ax - t * dx, Y - ay - t * dy)
        else:
            D = np.hypot(np.maximum(np.maximum(x0 - X, X - x1), 0),
                         np.maximum(np.maximum(y0 - Y, Y - y1), 0))
        return (slice(b, d), slice(a, c)), (D < r - 1e-9).astype(np.int16)

    def copper(self, kind, geo, hw, layers, sign, fixed):
        """One piece of copper: what it keeps other nets out of."""
        grid, vgrid = (self.fix, self.vfix) if fixed else (self.net, self.vnet)
        for w in self.widths:
            at, m = self.patch(kind, geo, hw + self.CLEAR + w / 2)
            for L in layers:
                grid[w][(L,) + at] += sign * m
        at, m = self.patch(kind, geo, hw + self.CLEAR + self.widths[0] / 2 + ROOM)
        for L in layers:
            self.near[(L,) + at] += sign * m
        at, m = self.patch(kind, geo, hw + self.CLEAR + self.vr)
        vgrid[at] += sign * m

    def hole(self, x, y, sign, r=None):
        at, m = self.patch("pt", (x, y), r or self.drill)
        self.holes[at] += sign * m

    def pad_rect(self, p):
        return (p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)

    def pad_layers(self, p):
        return (range(self.NL) if p["layer"] == self.g["MULTI"]
                else [self.layers.index(p["layer"])])

    def stamp_pads(self, name, sign):
        for p in self.pads.get(name, ()):
            self.copper("rect", self.pad_rect(p), 0, self.pad_layers(p),
                        sign, True)

    def fixed(self):
        g = self.g
        every = range(self.NL)
        for p in g["pads"]:
            self.pads.setdefault(p["net"] or "-", []).append(p)
            if p["layer"] == g["MULTI"]:
                self.hole(p["x"], p["y"], 1)
            else:
                at, m = self.patch("rect", self.pad_rect(p), self.vr + 0.3)
                self.inpad[at] += m
        for name in self.pads:
            self.stamp_pads(name, 1)
        chips = {}
        for p in g["pads"]:
            if p["layer"] != g["MULTI"]:
                chips.setdefault(p["ref"], []).append(p)
        for two in chips.values():
            if len(two) == 2:
                a, c = (self.pad_rect(p) for p in two)
                if a > c:
                    a, c = c, a
                gap = ((a[2], a[1], c[0], c[3]) if c[0] > a[2]
                       else (a[0], a[3], c[2], c[1]))
                at, m = self.patch("rect", gap, 0.01)
                self.under[(0,) + at] += UNDER * m
        for holes, r in ((g["MOUNT_HOLES"], g["MOUNT_R"]),
                         (g["POT_BOSSES"], g["BOSS_R"])):
            for x, y in holes:
                self.copper("pt", (x, y), r, every, 1, True)
        for b in [g["text_bbox"](s) for s in g["shapes"]] + g["ART_KEEP"]:
            if b is None:
                continue
            for w in self.widths:
                at, m = self.patch("rect", b[:4], w / 2 + 0.1)
                self.fix[w][(0,) + at] += m
            at, m = self.patch("rect", b[:4], self.vr + 0.1)
            self.vfix[at] += m
        edge = int(4 / STEP)
        for a in [self.fix[w][L] for w in self.widths for L in every] + [self.vfix]:
            a[:edge] += 1
            a[-edge:] += 1
            a[:, :edge] += 1
            a[:, -edge:] += 1

    def runs(self, path):
        """Split a cell path into (layer, corner points) and via points."""
        out, vias, run = [], [], [path[0]]
        for a, b in zip(path, path[1:]):
            if a[0] != b[0]:
                vias.append((a[1] * STEP, a[2] * STEP))
                out.append(run)
                run = [b]
            else:
                run.append(b)
        out.append(run)
        polys = []
        for run in out:
            pts = [run[0]]
            for a, b, c in zip(run, run[1:], run[2:]):
                if (b[1] - a[1], b[2] - a[2]) != (c[1] - b[1], c[2] - b[2]):
                    pts.append(b)
            pts.append(run[-1])
            if len(run) > 1:
                polys.append((run[0][0], [(p[1] * STEP, p[2] * STEP)
                                          for p in pts]))
        return polys, vias

    def stamp_net(self, name, sign):
        hw = self.width(name) / 2
        seen = set()
        for path in self.laid.get(name, ()):
            polys, vias = self.runs(path)
            for L, pts in polys:
                for a, b in zip(pts, pts[1:]):
                    self.copper("seg", (a, b), hw, [L], sign, False)
            for v in vias:
                if v in seen:
                    continue
                seen.add(v)
                self.copper("pt", v, self.vr, range(self.NL), sign, False)
                self.hole(v[0], v[1], sign)

    # -- ground ------------------------------------------------------------
    def ground(self):
        """One via per ground pad, beside it and not in it."""
        g, self.gnd, stubs = self.g, [], []
        hw = self.width("GND") / 2
        self.stamp_pads("GND", -1)
        for p in self.pads["GND"]:
            if p["layer"] == g["MULTI"]:
                continue
            unit = self.unit(p)
            cx = sum(q["x"] for q in unit) / len(unit)
            cy = sum(q["y"] for q in unit) / len(unit)
            # Under the body of an op-amp, to leave the way out of its pins
            # free; below any other part where there is room.
            up, side = (-1 if p["y"] > cy else 1), (-1 if p["x"] > cx else 1)
            ic = len(unit) > 4
            gy = p["h"] / 2 + self.vr + 0.6
            gx = p["w"] / 2 + self.vr + 0.6
            ways = ([(0, up), (0, -up)] if ic else
                    [(0, 1), (0, -1), (-side, 0), (side, 0)])
            spots = [(dx * (gx + k), dy * (gy + k)) for k in (0, .5, 1, 1.5, 2)
                     for dx, dy in ways]
            for dx, dy in spots + [(0, 0)]:
                x = round((p["x"] + dx) / STEP)
                y = round((p["y"] + dy) / STEP)
                if self.vfix[y, x] or self.vnet[y, x] or self.holes[y, x]:
                    continue
                # in line with the pad, not with the grid: no kink in the stub
                v = (p["x"] if dx == 0 else x * STEP,
                     p["y"] if dy == 0 else y * STEP)
                self.copper("pt", v, self.vr, range(self.NL), 1, False)
                self.hole(v[0], v[1], 1)
                self.gnd.append(v)
                if (dx, dy) != (0, 0):
                    seg = [(p["x"], p["y"]), v]
                    self.copper("seg", tuple(seg), hw, [0], 1, False)
                    stubs.append((0, seg))
                else:
                    print("ground via left in pad", p["ref"], p["num"])
                break
            else:
                print("no ground via for", p["ref"], p["num"])
        self.stubs = stubs
        self.stamp_pads("GND", 1)
        # Ground is settled before anything else, so it counts as fixed.
        for w in self.widths:
            self.fix[w] += self.net[w]
            self.net[w][:] = 0
        self.vfix += self.vnet
        self.vnet[:] = 0

    def unit(self, p):
        """All pads of the package a pad belongs to."""
        for u, sec in self.g["SOIC_SECTIONS"].items():
            if p["ref"] == u or p["ref"] in sec.values():
                refs = set(sec.values()) | {u}
                return [q for q in self.g["pads"] if q["ref"] in refs]
        return [q for q in self.g["pads"] if q["ref"] == p["ref"]]

    # -- routing -----------------------------------------------------------
    def pad_cells(self, p):
        """The cells along a pad's two centre lines: a trace that ends there
        meets the pad squarely."""
        cx, cy = round(p["x"] / STEP), round(p["y"] / STEP)
        rx = max(0, int((p["w"] / 2 - 0.7) / STEP))
        ry = max(0, int((p["h"] / 2 - 0.7) / STEP))
        c = ([(cx + k, cy) for k in range(-rx, rx + 1)]
             + [(cx, cy + k) for k in range(-ry, ry + 1)])
        return [(L, x, y) for L in self.pad_layers(p) for x, y in set(c)]

    def off_centre(self, extra, p):
        """Charge for crossing a pad anywhere but on its centre lines."""
        at, m = self.patch("rect", self.pad_rect(p), 0.01)
        for L in self.pad_layers(p):
            m = m.astype(np.float32)
            extra[(L,) + at] += OFF * m
            for l, x, y in self.pad_cells(p):
                if l == L:
                    extra[L, y, x] -= OFF

    def route(self, name, clash, first):
        """Lay one net.  clash is the price of a spot another net is using,
        or None to forbid it.  Returns (cost, paths)."""
        w, k = self.width(name), SHORT.get(name, 1.0)
        self.stamp_pads(name, -1)
        hard = self.fix[w] > 0
        vhard = self.vfix > 0
        extra = CROWD / k * (self.near > 0).astype(np.float32)
        extra += self.under / k
        vextra = (PADVIA / k * (self.inpad > 0)).astype(np.float32)
        if clash is None:
            hard |= self.net[w] > 0
            vhard |= self.vnet > 0
        else:
            extra += (self.net[w] > 0) * np.float32(clash) + self.hist
            vextra += (self.vnet > 0) * np.float32(clash * 6) + self.vhist
        self.stamp_pads(name, 1)
        vhard |= self.holes > 0
        hard, vhard = hard.astype(np.uint8), vhard.astype(np.uint8)
        mine = self.pads[name]
        for p in mine:
            self.off_centre(extra, p)
        todo = [self.pad_cells(p) for p in mine]
        tree = {c: 0.0 for c in todo.pop(first % len(mine))}
        total, paths = 0.0, []
        out = np.zeros((40000, 3), np.int32)
        cost = ctypes.c_double()
        while todo:
            tgt = np.zeros(hard.shape, np.uint8)
            # the nearest pad next: one target keeps the search narrow
            cells = min(todo, key=lambda t: min(
                abs(c[1] - t[0][1]) + abs(c[2] - t[0][2]) for c in tree))
            for c in cells:
                tgt[c[0], c[2], c[1]] = 1
            box = np.array([min(c[1] for c in cells), min(c[2] for c in cells),
                            max(c[1] for c in cells), max(c[2] for c in cells)],
                           np.int32)
            src = np.array([(c[0], c[1], c[2]) for c in tree], np.int32)
            srcc = np.array(list(tree.values()), np.float32)
            n = self.fn(self.NX, self.NY, self.NL, hard, extra, vhard, vextra,
                        np.ascontiguousarray(src), srcc, len(src), tgt, box,
                        np.array([-1, 1, 0], np.int32), GRAIN, DIAG,
                        BEND / STEP / k, CORNER / STEP / k, VIA / STEP / k,
                        1.0 if clash is None else 1.35, out, len(out),
                        ctypes.byref(cost))
            if n < 1:
                return None
            path = [tuple(int(v) for v in c) for c in out[:n]]
            total += cost.value * STEP * k
            paths.append(path)
            todo.remove(cells)
            tree.update({c: 0.0 for c in cells})
            layers = {}
            for a, b in zip(path, path[1:]):
                if a[0] != b[0]:         # a via may be left on any layer
                    layers[a[1], a[2]] = 1
                    vhard[max(0, a[2] - 5):a[2] + 6,
                          max(0, a[1] - 5):a[1] + 6] = 1
            for c in path:
                tree.setdefault(c, TEE / STEP / k)
            for x, y in layers:
                for L in range(self.NL):
                    tree[L, x, y] = 0.0
        return total, paths

    def lay(self, name, got):
        self.price[name], self.laid[name] = got
        self.stamp_net(name, 1)

    def lift(self, name):
        self.stamp_net(name, -1)
        return self.price.pop(name, None), self.laid.pop(name, [])

    def clashes(self):
        """Nets that sit on another one, and mark where for next time."""
        bad = set()
        for name in list(self.laid):
            old = self.lift(name)
            w = self.width(name)
            seen = set()
            for path in old[1]:
                for a, b in zip(path, path[1:]):
                    if a[0] != b[0] and (self.vnet[a[2], a[1]]
                                         or self.holes[a[2], a[1]]):
                        self.vhist[a[2] - 3:a[2] + 4, a[1] - 3:a[1] + 4] += 6
                        bad.add(name)
                for c in path:
                    if self.net[w][c[0], c[2], c[1]] and c not in seen:
                        seen.add(c)
                        bad.add(name)
            for L, x, y in seen:
                self.hist[L, y, x] += 0.5
            self.lay(name, old)
        return bad


def main():
    g = load()
    b = Board(g)
    rng = random.Random(TRY)
    b.ground()
    names = [n for n in g["netdoc"]["nets"]
             if n not in g["PLANE_NETS"] and len(b.pads.get(n, ())) > 1]
    span = g["_pad_span"]
    names.sort(key=lambda n: span(n) * rng.uniform(0.6, 1.4))
    clash = 0.6
    todo = list(names)
    for turn in range(45):
        for name in todo:
            if name in b.laid:
                b.lift(name)
            got = b.route(name, clash, rng.randrange(9))
            if got is None:
                raise SystemExit("%s cannot be routed at all" % name)
            b.lay(name, got)
        bad = b.clashes()
        print("round %d: %d nets clash" % (turn, len(bad)), flush=True)
        if not bad:
            break
        todo = [n for n in names if n in bad]
        rng.shuffle(todo)
        clash = min(clash * 1.45, 60)
    else:
        raise SystemExit("still clashing")

    def total():
        return sum(b.price.values())

    b.hist[:] = 0
    b.vhist[:] = 0
    last = None
    for turn in range(8):
        rng.shuffle(names)
        for name in names:
            old = b.lift(name)
            tries = [t for t in (b.route(name, None, k)
                                 for k in range(min(4, len(b.pads[name])))) if t]
            b.lay(name, min(tries, key=lambda t: t[0]) if tries else old)
        print("polish %d: cost %.0f" % (turn, total()), flush=True)
        if last is not None and last - total() < 25:
            break
        last = total()

    routes, vias = [], []
    for name in sorted(b.laid):
        for path in b.laid[name]:
            polys, vs = b.runs(path)
            routes += [[b.layers[L], name, pts] for L, pts in polys]
            vias += [[x, y, name] for x, y in vs]
    routes += [[b.layers[L], "GND", pts] for L, pts in b.stubs]
    vias += [[x, y, "GND"] for x, y in b.gnd]
    vias = [list(v) for v in dict.fromkeys(map(tuple, vias))]
    mm = sum(math.dist(p, q) for _l, n, pts in routes if n != "GND"
             for p, q in zip(pts, pts[1:])) * 0.254
    bends = sum(len(pts) - 2 for _l, n, pts in routes)
    with open(OUT, "w") as f:
        f.write('{"key": %s,\n "vias": [\n%s],\n "routes": [\n%s]}\n' % (
            json.dumps(g["_routes_key"]()),
            ",\n".join("  " + json.dumps(v) for v in vias),
            ",\n".join("  " + json.dumps(r) for r in routes)))
    print("RESULT try %d: %.0f mm, %d bends, %d vias, cost %.0f"
          % (TRY, mm, bends, len(vias), total()))


if __name__ == "__main__":
    main()
