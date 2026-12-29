#!/usr/bin/env python3
"""Lay the board out on a grid, and write tools/placement.json.

    python3 tools/arrange_board.py

The anneal in gen_pcb_smd.py puts each part wherever its wiring is shortest,
which routes well and looks scattered.  This does it the other way round.
The arrangement is drawn by hand below - the three op-amps in one line, one
mute block repeated three times, one output block under each socket - and the
only thing searched is which filter part goes in which cell of the grid.

It does not route.  Run gen_pcb_smd.py afterwards for the verdict.
"""

import contextlib
import io
import json
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GEN = os.path.join(HERE, "gen_pcb_smd.py")
OUT = os.path.join(HERE, "placement.json")

# Rows and columns, in units of 0.254 mm.  A1/A2 are above the op-amps and
# B1/B2 below them.
PITCH = 20
ROW = {"OUT": 61.0, "A1": 83.3, "A2": 99.0, "IC": 121.5, "B1": 148.0,
       "B2": 167.5}
IC_X = {"U1": 140, "U2": 280, "U3": 420}
IC_ROT = int(os.environ.get("IC_ROT", 90))
SOCKET = {"HIGH": 415.15, "MID": 335.15, "LOW": 223.15}
MUTE_X = {"LOW": 381, "MID": 441, "HIGH": 501}
SWITCH_X = {"HIGH": 459.65, "MID": 267.65, "LOW": 75.65}

FIXED = {
    "#TITLE": (-6.0, 100.0, 0),
    "C0": (100, 158, 0),
    "J6": (211.65, 160, 0),
    "C11": (486, ROW["OUT"], 0), "C12": (532, ROW["OUT"], 0),
    "C16": (541, 124, 0),
    "D4": (480, ROW["B2"], 180), "R40": (480, ROW["B1"], 0),
}
# Pins 4 and 11 are the middle pin of each side, so the supply capacitors
# sit dead centre above and below every op-amp.
_top, _bot = ("A2", "B1") if IC_ROT == 90 else ("B1", "A2")
for _u, _plus, _minus in (("U1", "C5", "C6"), ("U2", "C7", "C8"),
                          ("U3", "C9", "C10")):
    FIXED[_u] = (IC_X[_u], ROW["IC"], IC_ROT)
    FIXED[_plus] = (IC_X[_u], ROW[_top], 0)
    FIXED[_minus] = (IC_X[_u], ROW[_bot], 0)
for _k, _band in enumerate(("HIGH", "MID", "LOW")):
    _x = SOCKET[_band]
    FIXED["R%d" % (28 + _k)] = (_x - 26, ROW["OUT"], 180)
    FIXED["C%d" % (13 + _k)] = (_x, ROW["OUT"], 180)
    FIXED["R%d" % (25 + _k)] = (_x + 28, ROW["OUT"], 180)
    _x = MUTE_X[_band]
    FIXED["Q%d" % (_k + 1)] = (_x, ROW["B1"] - .5, 0)
    FIXED["D%d" % (_k + 1)] = (_x, ROW["B2"], 180)
    FIXED["R%d" % (31 + _k)] = (_x + PITCH, ROW["B1"], 0)
    FIXED["R%d" % (34 + _k)] = (_x + PITCH, ROW["B2"], 0)
    FIXED["R%d" % (37 + _k)] = (SWITCH_X[_band] + 21.5, 200, 90)

# 203 is the committed board: of nine seeds routed, 200-208, four came out
# clean and it had the best mix of wire length and vias.
FIRST = int(os.environ.get("FIRST", 203))
TRIES = int(os.environ.get("TRIES", 1))

FREE = ("R1 R2 R3 R4 R5 R6 R7 R8 R9 R10 R11 R12 R13 R14 R15 R16 R17 R18 R19 "
        "R20 R21 R22 R23 R24 C1 C2 C3A C3B C4A C4B TP1 TP2").split()
# Cells kept clear for the stage names printed on the board.
HEADINGS = {("A1", x) for x in (80, 100, 120, 220, 240, 260, 360, 380)}
# Extra weight per net.  The input buffer's pin is the highest impedance
# on the board and sits ahead of all the gain, so its wiring stays short.
WEIGHT = {"N160_280": 4.0, "INPUT": 2.0, "+15V": 0.5, "-15V": 0.5, "GND": 0.0}
# So are the op-amps' inverting inputs: a long wire there picks up noise and
# loads the amplifier with stray capacitance.
WEIGHT.update(dict.fromkeys(("N530_100", "N950_300", "N1400_300", "N530_700",
                             "N950_900", "N1400_900", "N1680_900"), 3.0))


def load():
    os.environ.update(SWEEP="1", PLANE_PREFILTER_ONLY="1")
    g = {"__name__": "arrange", "__file__": GEN}
    sys.path.insert(0, HERE)
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            exec(compile(open(GEN).read(), GEN, "exec"), g)
        except SystemExit:
            pass
    return g


def main():
    g = load()
    p, geom, value = g["PLACER"], g["GEOM"], g["VALUE"]
    edge = [r for r in g["POSE"] if r not in FIXED and r not in FREE]
    for ref, pose in list(FIXED.items()) + [(r, g["POSE"][r]) for r in edge]:
        p.set_pose(p.idx[ref], *pose)
    taken = []
    for ref in list(FIXED) + edge:
        i = p.idx[ref]
        x, y, r = float(p.X[i]), float(p.Y[i]), p.R[i]
        b = geom[ref][r]["box"]
        taken.append((x + b[0], y + b[1], x + b[2], y + b[3], ref))
    for a in range(len(taken)):
        for b in range(a):
            if g["boxes_overlap"](taken[a], taken[b]):
                print("overlap", taken[a][4], taken[b][4])

    def fits(ref, cell):
        b = geom[ref][0]["box"]
        x, y = cell[1], ROW[cell[0]]
        me = (x + b[0], y + b[1], x + b[2], y + b[3])
        return cell not in HEADINGS and not any(
            g["boxes_overlap"](me, t) for t in taken)

    cells = [(row, x) for row in ("A1", "A2", "B1", "B2")
             for x in range(60, 361, PITCH)]
    big = [r for r in FREE if value.get(r) == "33nF"]
    ok = {r: {c for c in cells if fits(r, c)
              and not (r in big and c[0] in ("A1", "B2"))
              and not (r.startswith("TP") and c[0] == "A1")} for r in FREE}
    nets = {}
    names = [n for n in g["netdoc"]["nets"]]
    where = {}
    for q in g["pads"]:
        where.setdefault(q["net"], []).append((q["ref"], q["num"]))
    # Pad offsets, measured off the drawn footprints rather than assumed.
    for ni, members in enumerate(p.nets):
        pts = []
        for j, k in members:
            ref = p.parts[j].ref
            if ref in FREE:
                off = {}
                for r in (0, 180):
                    p.set_pose(j, 0, 0, 0 if ref.startswith("TP") else r)
                    off[r] = tuple(float(v) for v in p.pad_xy(j, k))
                pts.append((ref, off))
            else:
                pts.append((None, tuple(float(v) for v in p.pad_xy(j, k))))
        nets[ni] = pts
    label = {}
    for ni, members in enumerate(p.nets):
        j, k = members[0]
        label[ni] = next((n for n in names if len(where.get(n, ())) ==
                          len(members) and sorted(p.parts[a].ref for a, _ in
                          members) == sorted(_owner(g, r) for r, _ in
                          where[n])), "?")
    use = {ni for ni, pts in nets.items() if any(r for r, _ in pts)
           and label[ni] != "GND"}
    of = {r: [ni for ni in use if any(q == r for q, _ in nets[ni])]
          for r in FREE}

    def length(ni, pose):
        pts = [(o[pose[r][1]][0] + pose[r][0][1],
                o[pose[r][1]][1] + ROW[pose[r][0][0]]) if r else o
               for r, o in nets[ni]]
        left, near, total = pts[1:], None, 0.0
        near = [abs(pts[0][0] - x) + abs(pts[0][1] - y) for x, y in left]
        while left:
            k = min(range(len(left)), key=near.__getitem__)
            total += near.pop(k)
            cx, cy = left.pop(k)
            near = [min(d, abs(cx - x) + abs(cy - y))
                    for d, (x, y) in zip(near, left)]
        return total * WEIGHT.get(label[ni], 1.0)

    best = (1e9, None)
    for seed in range(FIRST, FIRST + TRIES):
        rng = random.Random(seed)
        pose, used = {}, {}
        for r in big + [r for r in FREE if r not in big]:
            c = rng.choice(sorted(ok[r] - set(used)))
            pose[r], used[c] = (c, 0), r
        cost = {ni: length(ni, pose) for ni in use}
        total = sum(cost.values())
        steps = 60000
        for s in range(steps):
            t = 60.0 * (0.4 / 60.0) ** (s / steps)
            r = rng.choice(FREE)
            c, q = pose[r]
            change = {}
            if rng.random() < 0.25:
                change[r] = (c, 180 - q)
            else:
                to = rng.choice(cells)
                if to == c or to not in ok[r]:
                    continue
                other = used.get(to)
                if other:
                    if c not in ok[other]:
                        continue
                    change[other] = (c, pose[other][1])
                change[r] = (to, rng.choice((q, 180 - q)))
            old = {k: pose[k] for k in change}
            pose.update(change)
            hit = {ni for k in change for ni in of[k]}
            new = {ni: length(ni, pose) for ni in hit}
            d = sum(new.values()) - sum(cost[ni] for ni in hit)
            if d <= 0 or rng.random() < math.exp(-d / t):
                cost.update(new)
                total += d
                for k in old:
                    used.pop(old[k][0], None)
                for k in change:
                    used[pose[k][0]] = k
            else:
                pose.update(old)
        print("try %d: %.0f mm of straight-line wiring" % (seed, total * .254),
              flush=True)
        if total < best[0]:
            best = (total, dict(pose))
    out = {r: g["POSE"][r] for r in edge}
    out.update(FIXED)
    out.update({r: (c[1], ROW[c[0]], 0 if r.startswith("TP") else q)
                for r, (c, q) in best[1].items()})
    # Pose is relative to the part area; keep the bounding box pinned to 0,0.
    old = json.load(open(OUT))
    sys.path.insert(0, HERE)
    import refine_board
    refine_board.write({"route_seed": old["route_seed"], "order": [],
                        "pose": out}, OUT)
    print("wrote", OUT)


def _owner(g, ref):
    """Pads belong to op-amp sections and pot gangs; the placer moves the
    whole package."""
    for u, sec in g["SOIC_SECTIONS"].items():
        if ref in sec.values():
            return u
    for pot, gangs in g["POT_GANGS"].items():
        if ref in gangs:
            return pot
    return ref


if __name__ == "__main__":
    main()
