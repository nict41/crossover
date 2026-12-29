#!/usr/bin/env python3
"""Tidy the committed placement one part at a time, judged by the router.

    python3 tools/refine_board.py --minutes 30 --jobs 3

find_board.py looks for a new board.  This improves the one we have: it
starts from tools/placement.json, proposes moving or turning a single part
to where its straight-line wiring is shorter, ROUTES the result with
one round of rip-up, and keeps the move only if the board verifies with
less copper and fewer vias.  The straight-line figure only orders the
queue.  Every acceptance is made on finished copper, because a placement
surrogate has misled this project six times.

The edge rows never move, and no part may stray further than the distance
limits in gen_pcb_smd.py allow (bypass capacitors, mute chain, input).
"""

import argparse
import contextlib
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
GEN = os.path.join(HERE, "gen_pcb_smd.py")
POSES = os.path.join(HERE, "placement.json")
VIA_MM = 3.0        # a via is worth this much trace


def write(board, path):
    """board is {"route_seed", "order", "pose"}, one part to a line."""
    with open(path, "w") as f:
        f.write('{"route_seed": %d,\n "order": %s,\n "pose": {\n%s\n}}\n' % (
            board["route_seed"], json.dumps(board["order"]), ",\n".join(
                " %s: %s" % (json.dumps(k), json.dumps(list(v)))
                for k, v in sorted(board["pose"].items()))))


def load_placer():
    """gen_pcb_smd.py's own Placer, stopped before it routes anything."""
    os.environ.update(SWEEP="1", PLANE_PREFILTER_ONLY="1")
    g = {"__name__": "refine", "__file__": GEN}
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            exec(compile(open(GEN).read(), GEN, "exec"), g)
        except SystemExit:
            pass
    del os.environ["SWEEP"], os.environ["PLANE_PREFILTER_ONLY"]
    return g["PLACER"], g["POSE"]


def route(pose, route_with, slot=0):
    """(score, summary, board) for this placement, fully routed.  Starts
    from a net order known to work, which is what makes a trial seconds."""
    trial = "%s.%d.%d" % (POSES, os.getpid(), slot)
    board = dict(route_with, pose=pose)
    write(board, trial)
    env = {k: v for k, v in os.environ.items() if k not in ("SEED", "ROUTE_SEED")}
    env.update(SWEEP="1", PLACEMENT=trial, NO_PLACE_CACHE="1",
               MAX_EXPAND="1500000", RIPUP_ROUNDS="1")
    try:
        out = subprocess.run([sys.executable, GEN], env=env, timeout=75,
                             capture_output=True, text=True).stdout
    except subprocess.TimeoutExpired:
        return float("inf"), "timeout", board
    finally:
        os.remove(trial)
    bad = re.search(r"^DRC PROBLEMS \((\d+)\)", out, re.M)
    mm = re.search(r"^routing: (\d+) mm", out, re.M)
    vias = re.search(r"(\d+) vias", out)
    order = re.search(r"^order: (.*)$", out, re.M)
    if not (bad and mm and vias and order):
        return float("inf"), "no verdict", board
    bad, mm, vias = int(bad.group(1)), int(mm.group(1)), int(vias.group(1))
    board.update(order=json.loads(order.group(1)), bad=bad)
    return (1000.0 * bad + mm + VIA_MM * vias,
            "%d mm, %d vias, %d problem(s)" % (mm, vias, bad), board)


class Board:
    def __init__(self):
        self.p, pose = load_placer()
        for ref, (x, y, r) in pose.items():
            self.p.set_pose(self.p.idx[ref], x, y, r)
        self.limit = self.p.near_penalty() + 1.0

    def pose(self, change=None):
        p = self.p
        out = {q.ref: (float(p.X[i]), float(p.Y[i]), p.R[i])
               for i, q in enumerate(p.parts)}
        if change:
            out[p.parts[change[0]].ref] = change[1]
        return out

    def wire(self, i):
        """Straight-line length of the nets part i is on, spanning tree."""
        total = 0.0
        for ni in self.p.of_part[i]:
            pts = [self.p.pad_xy(j, k) for j, k in self.p.nets[ni]]
            near = {n: math.dist(pts[0], pts[n]) for n in range(1, len(pts))}
            while near:
                n = min(near, key=near.get)
                total += near.pop(n)
                for m in near:
                    near[m] = min(near[m], math.dist(pts[n], pts[m]))
        return total

    def fits(self, i, to):
        p = self.p
        home, size = (float(p.X[i]), float(p.Y[i]), p.R[i]), p.extent()
        p.set_pose(i, *to)
        ok = (p.overlap_of(i) < 1e-9 and p.extent() == size
              and p.edge_violation() < 1e-9
              and p.near_penalty() <= self.limit)
        p.set_pose(i, *home)
        return ok

    def moves(self, i, tried, reach=48, step=4, floor=4.0):
        """[(gain, part, pose)] for part i, best first, legal ones only."""
        p = self.p
        x, y, r = float(p.X[i]), float(p.Y[i]), p.R[i]
        size = p.extent()
        base, out = self.wire(i), []
        for q in p.all_rots[i]:
            for dx in range(-reach, reach + 1, step):
                for dy in range(-reach, reach + 1, step):
                    to = (x + dx, y + dy, q)
                    if (i, to) in tried or to == (x, y, r):
                        continue
                    p.set_pose(i, *to)
                    if p.overlap_of(i) > 1e-9:
                        continue
                    gain = base - self.wire(i)
                    if (gain > floor and p.extent() == size
                            and p.edge_violation() < 1e-9
                            and p.near_penalty() <= self.limit):
                        out.append((gain, i, to))
        p.set_pose(i, x, y, r)
        return sorted(out, reverse=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args()
    end = time.time() + 60 * a.minutes
    b = Board()
    p, tried, rng = b.p, set(), random.Random(1)
    loose = [i for i, q in enumerate(p.parts) if not q.group]

    # A part that overlaps something goes to the nearest place it fits.
    for i in sorted(loose, key=p.overlap_of, reverse=True):
        if p.overlap_of(i) > 1e-9:
            fits = b.moves(i, tried, floor=-1e9)
            if fits:
                p.set_pose(i, *fits[0][2])
                print("unblocked %s" % p.parts[i].ref, flush=True)

    board = json.load(open(POSES))
    best, text, board = route(b.pose(), board)
    print("start: %s" % text, flush=True)
    if best == float("inf"):
        return 1
    write(board, POSES)
    options = {i: b.moves(i, tried)[:3] for i in loose}
    with ThreadPoolExecutor(max_workers=a.jobs) as pool:
        while time.time() < end:
            batch = sorted((m[0] for m in options.values() if m),
                           reverse=True)[:a.jobs]
            if not batch:
                print("no single move left to try", flush=True)
                break
            for _g, i, to in batch:
                tried.add((i, to))
                options[i].pop(0)
            got = list(pool.map(lambda k: route(b.pose(batch[k][1:]), board, k),
                                range(len(batch))))
            k = min(range(len(batch)), key=lambda k: got[k][0])
            # Shorter but not quite clean: the same parts, other net orders.
            bad = got[k][2].get("bad", 99)
            if 0 < bad <= 3 and got[k][0] - 1000 * bad < best - 20:
                again = [dict(board, order=[], route_seed=s)
                         for s in rng.sample(range(1, 1000), a.jobs)]
                more = list(pool.map(
                    lambda n: route(b.pose(batch[k][1:]), again[n], n),
                    range(a.jobs)))
                got[k] = min(more + [got[k]], key=lambda g: g[0])
            for j, (_g, i, _to) in enumerate(batch):
                print("%s %-4s %s" % ("keep " if j == k and got[j][0] < best
                                      else "  no ", p.parts[i].ref,
                                      got[j][1]), flush=True)
            if got[k][0] < best:
                best, _text, board = got[k]
                p.set_pose(batch[k][1], *batch[k][2])
                write(board, POSES)
                # Only the parts wired to the one that moved have new
                # options; the rest just have to still fit.
                mine = set(p.of_part[batch[k][1]])
                for i in loose:
                    if mine & set(p.of_part[i]):
                        options[i] = b.moves(i, tried)[:3]
                    else:
                        options[i] = [m for m in options[i] if b.fits(*m[1:])]


if __name__ == "__main__":
    sys.exit(main())
