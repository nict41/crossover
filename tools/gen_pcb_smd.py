#!/usr/bin/env python3
"""
Routed SMD board for the `retuned-quad-smd` variant - JLCPCB fab + assembly.

Reads docs/netlist-esp-p148-3way-crossover-retuned-quad-smd.json, places SMD
footprints matching real LCSC parts, routes every net (including ground) with a
two-layer grid maze router, then verifies the result two ways that do not trust
the router:

  connectivity  rasterise each net's copper across both layers, vias linking
                them, flood-fill from one pad, and require every other pad of
                that net to be reached.
  clearance     rasterise all copper by net, dilate by the clearance rule, and
                require that no two different nets ever overlap.

Also writes JLCPCB-format BOM and CPL files.

Units: 1 unit = 10 mil = 0.254 mm.  Everything is placed on a 0.5-unit grid so
that pad centres land exactly on the routing grid.
"""

import hashlib
import json
import math
import os
import re
import sys
from heapq import heappush, heappop

import numpy as np

import cgeom
import croute
import place

MM = 1.0 / 0.254
TOP, BOT, TOPSILK, OUTLINE, MULTI = 1, 2, 3, 10, 11
# EasyEDA Std numbers its inner copper layers from 21.
INNER1, INNER2 = 21, 22

# The stackup.
#
# Four layers, because two ran out.  The board that added the three panel
# mute buttons could not be routed clean at two layers in ~115 placement
# seeds - eight nets left in pieces, both supply rails among them - on a
# board only 54% utilised.  That is the signature of running out of
# CHANNELS rather than of area, and the fix for that is layers.  Finer
# design rules were measured first and were worse (see CLAUDE.md).
#
#   L1  TopLayer     signal, all the SMD pads, GND pour
#   L2  Inner1       SOLID GND PLANE - not routable, no signal ever
#   L3  Inner2       signal
#   L4  BottomLayer  signal, GND pour
#
# Three signal layers and one uninterrupted ground: the standard analogue
# 4-layer arrangement, and it does two separate things for this board.
# The obvious one is 50% more routing capacity. The other is that GND
# stops depending on a pour threading between pads on the SIGNAL layers -
# every ground pad now reaches the plane straight down through a via -
# which is what used to produce "the ground pour does not reach N pad(s)".
#
# `LAYERS=2` builds the old two-layer board, which is what every
# measurement in the docs before this change was taken on.
FOURLAYER = os.environ.get("LAYERS", "4") != "2"
# grid index -> EasyEDA layer id.  The old code used `index + 1` and
# `layer - 1` to convert, which happened to be right for exactly two
# layers and is why this is now a table.
GRID_LAYER = [TOP, INNER1, INNER2, BOT] if FOURLAYER else [TOP, BOT]
LAYER_GRID = {lid: i for i, lid in enumerate(GRID_LAYER)}
NLAY = len(GRID_LAYER)
# The plane layer is a real copper layer that the router may not put a
# track on.  It is excluded from the routing grid rather than filled with
# an occupying net, because a through-hole via has to pass through it -
# the antipad is cut by the pour, not by the router.
PLANE_L = LAYER_GRID[INNER1] if FOURLAYER else -1
ROUTE_L = [i for i in range(NLAY) if i != PLANE_L]
ALL_COPPER = set(GRID_LAYER)

# ---- three things out of the standard routing trick book -----------------
#
# All three default to OFF (the values below reproduce the old router
# exactly), because each one has to earn its place by measurement on this
# board rather than by being a well-known good idea.
#
# 1. VIA_COST - what a layer change costs, in units of one planar step.
#    24 dates from the two-layer board, where every via also punched a hole
#    through the ground pour on both sides.  With a dedicated plane and
#    three signal layers a via is cheap in reality, and an over-priced via
#    makes the router take long planar detours through channels other nets
#    need instead of just dropping a layer.
VIA_COST = float(os.environ.get("VIA_COST", 24))
#
# 2. LAYER_BIAS - the layer direction preference, the oldest trick in
#    multi-layer routing.  Give each signal layer a grain and charge extra
#    for going against it; tracks on a layer then run PARALLEL rather than
#    crossing, so they stop cutting up each other's channels, and a via
#    turns the corner.  Top and Bottom get x, the inner signal layer gets
#    y, so adjacent routing layers are orthogonal.  1.0 disables it.
LAYER_BIAS = float(os.environ.get("LAYER_BIAS", 1.0))
_AXIS = {TOP: 0, INNER2: 1, BOT: 0}
LAYER_AXIS = [(-1 if i == PLANE_L else _AXIS.get(GRID_LAYER[i], -1))
              for i in range(NLAY)]
LAYER_AXIS_ARR = np.ascontiguousarray(LAYER_AXIS, dtype=np.int32)
#
# 3. DIAG_ROUTE - 45-degree (octilinear) steps in the search itself.  The
#    chamfering applied to finished polylines is cosmetic and happens far
#    too late to open a channel; a Manhattan-only grid simply cannot use a
#    gap that runs diagonally, and the corner of a pad is exactly such a
#    gap.  Corner-cutting is refused: a diagonal step is legal only when
#    both orthogonal cells beside it are free.
DIAG_ROUTE = os.environ.get("DIAG_ROUTE", "0") != "0"

# The placer's congestion gauge counts how many tracks fit across one cell,
# and that is per ROUTING layer.  Its calibrated value (3.0, "one layer's
# worth" - see place.py, where the geometric two-layer figure is explained
# and rejected) was measured on the two-layer board, so it scales with the
# number of layers a track can actually use rather than being re-guessed.
# setdefault, so SUPPLY=... on the command line still overrides it - and
# _place_key() hashes SUPPLY, so changing the stackup invalidates the
# placement cache by itself.
os.environ.setdefault("SUPPLY", "%g" % (3.0 * len([i for i in range(NLAY)
                                                   if i != PLANE_L]) / 2.0))


def grid_layers(layer):
    """Grid indices a pad/track on EasyEDA layer `layer` occupies."""
    return list(range(NLAY)) if layer == MULTI else [LAYER_GRID[layer]]

# 4.0 units = 1.016mm text height, comfortably over JLCPCB's stated
# ~1.0mm legibility minimum (was 2.2-2.6 units = 0.56-0.66mm - about
# half that, flagged by an independent DFM review as a real risk
# specifically because the connector pin-name labels are how this
# board gets wired without the schematic to hand).  Used for R/C
# designators, which nobody needs to read at a glance while wiring the
# board up - LABEL_SIZE below is for everything that IS read that way.
DESIG_SIZE = 4.0

# Bigger than DESIG_SIZE, for every label that isn't an R or C value:
# connector/pot designators (J*, TP*, U*, VR*) and every functional
# pin-name label (IN, GND, +15V, HIGH VOL, HIGH/MID, ...).  Those are the
# text a person actually reads while wiring the board up or setting a
# knob, not while probing a specific resistor - worth the extra size and
# the board area it costs.
LABEL_SIZE = 5.0

# 8 mil.  An env knob only so the fab's finer capability can be MEASURED
# against this board - JLCPCB's 2-layer process does 6 mil as standard -
# not because it should be turned down casually: every clearance claim in
# the docs and in verify()'s summary line is this number.
CLEAR = float(os.environ.get("CLEAR", 0.8))

# Silkscreen line width.  0.8 units = 0.203 mm, against JLCPCB's 0.15 mm
# minimum printable width - below that the fab may thin the line or drop it
# entirely.  This was 0.5 units (0.127 mm) for body outlines and 0.4
# (0.102 mm) for the terminal-block wire-entry marks, i.e. every silk line
# on the board was under the minimum, which nothing in the DRC checks
# because it is a fab limit rather than a geometry error.  EasyEDA's own
# footprint for the RK097 pot (LCSC C470577) draws its outline at 1.0 unit;
# 0.7 keeps real margin over the limit while costing less courtyard than
# matching them exactly.
SILK_W = 0.7

# Trace width by purpose, not one width for everything.  Signal traces carry a
# few mA at most; +15V/-15V/GND carry the combined supply current of both quad
# op-amps and (for GND) the audio return path, so they get twice the copper -
# lower resistance and inductance, and a trace that reads as a supply rail
# rather than a signal line.
#
# IPC-2221 (external layer, 1oz Cu, dT=10C, I = 0.048*dT^0.44*(w[mil]*1.378)^0.725)
# gives ~886 mA at 10 mil and ~1.25 A at 16 mil - either is >15x the ~58 mA
# worst-case combined quiescent+load current of two MC33079 packages, so
# current capacity was never the binding constraint at any width considered.
# The real reason to size these near their pads' short dimension (40 mil for
# an 0805 pad) rather than the current-only minimum: a trace noticeably
# thinner than about 1/3 of the pad it lands on reads as an error, not a
# design choice, and is worth a few mm of board area to avoid.
#
# Those reasons gave 12 and 16 mil.  They were doubled for looks on
# 2026-12-30: the owner likes bold traces and the board had the room.
# No trace runs between two SOIC pins at either width: the gap is 2.5 units
# and even 12 mil needs 1.2 + 2 x 0.8 = 2.8.
SIG_W = float(os.environ.get("SIG_W", 2.4))   # (1:1.7 vs an 0805 pad)
PWR_W = float(os.environ.get("PWR_W", 3.2))   # 32 mil - +15V, -15V, GND
POWER_NETS = {"+15V", "-15V", "GND"}


def net_width(name):
    return PWR_W if name in POWER_NETS else SIG_W


MAX_W = max(SIG_W, PWR_W)
VIA_PAD, VIA_DRILL = 2.8, 1.2         # 0.20mm annular ring (was 0.15mm - no margin)
# Narrowest strip of ground pour that counts as connected copper.  JLCPCB's
# minimum copper width is 0.127 mm; 1 unit (0.254 mm) leaves real margin and
# stops a hairline neck in the model standing in for a connection the fab
# would never make.
POUR_MIN_W = 1.0
# The clearance the emitted COPPERAREA declares (its clearanceWidth field),
# and therefore the gap the importer holds between the pour and everything
# else.  1 unit = 0.254 mm = 10 mil, comfortably above the 8 mil the rest of
# the board is checked to.
POUR_CLEAR = 1.0

# The seed that produced the committed board.  One constant, read once:
# the placement cache key used to read SEED with its own default ("8")
# while the placer read another (11), which was self-consistent only by
# luck - both defaults applied together or not at all.
# The committed board on the 4-layer stackup with the two pinned edge rows.
# Found by find_board.py over 24 seeds and then a route-order sweep.  A
# bare
# `python3 tools/gen_pcb_smd.py` has to rebuild the committed artifacts,
# so the winning pair are the defaults rather than something you have to
# know to pass on the command line.
SEED = int(os.environ.get("SEED", 17))

# Nets carried by the copper pour instead of by traces.  Ground is one:
# the board already had a GND pour on both layers, and routing GND as a
# net as well made it pay for ground twice - with the routed copy going
# FIRST and taking the best channels.  See pour_connectivity(), which is
# what makes relying on the plane safe.
PLANE_NETS = {"GND"}
# Hole edge to hole edge, as the fab's drill needs it - 0.5 mm, in units.
# A drilling limit, not an electrical one, so it applies between two holes
# on the SAME net just as much as between different ones.
MIN_HOLE_GAP = 0.5 / 0.254
# Routing grid.  Pad centres all land on 0.5 (see the module docstring), so
# 0.5 is the coarsest grid that still puts every pad exactly on a routing
# node - but it is NOT equivalent to 0.25, because the grid also sets how
# many parallel channels fit between obstacles.  Measured on the same
# layout: 0.5 runs ~3x faster (1m47 vs 5m35) and routes strictly worse
# (6 nets left in pieces vs 4).
#
# So 0.25 is the production setting, and GRID=0.5 is a deliberately
# cheaper, strictly more pessimistic filter for board-size searches: a
# size that comes back clean at 0.5 will almost certainly be clean at
# 0.25, while a size that fails at 0.5 may still be fine - which makes it
# useful for finding candidates fast, and useless for ruling them out.
# Combined with running four sizes at once (scratchpad psweep.sh), that is
# the ~12x that makes sweeping practical; every candidate still gets
# confirmed at 0.25 before it becomes the committed board.
GRID = float(os.environ.get("GRID", 0.25))
# "py" forces the reference Python router; anything else uses the compiled
# kernel when it is available.  See astar().
ROUTER = os.environ.get("ROUTER", "c")

_next = [100]


def gid():
    _next[0] += 1
    return "gge%d" % _next[0]


shapes, pads, placed = [], [], []
REPORT = []            # 'note:' lines under the board line


def d_pt_rect(px, py, r):
    return math.hypot(max(r[0] - px, 0, px - r[2]), max(r[1] - py, 0, py - r[3]))
PARTS = {}

LCSC = {                              # verified live against the JLCPCB API
    "MC33079": ("C9376", "SOIC-14", "extended", 25307),
    "100R":    ("C17408", "0805", "basic", 7430702),
    "4.7k":    ("C17673", "0805", "basic", 6989256),
    "5.6k":    ("C4382", "0805", "basic", 787448),
    "10k":     ("C17414", "0805", "basic", 34645450),
    # 47k and 100k joined the BOM with R1's input impedance and the output
    # bleeders.  Same UNI-ROYAL 0805 1% family as the rest, and the MPN
    # decodes the value: 0805W8F-<3 sig figs><decade>, cross-checked
    # against three entries already verified here (C17408 = 1000 = 100R,
    # C17414 = 1002 = 10k, C17673 = 4701 = 4.7k).  So 4702 = 47k and
    # 1003 = 100k.  Marked extended rather than basic because the search
    # API does not report library membership and guessing "basic" is the
    # direction that UNDER-states the assembly cost.
    "47k":     ("C17713", "0805", "extended", 1661600),
    "100k":    ("C17407", "0805", "extended", 248500),
    # The mute chain.  Same UNI-ROYAL family and the same MPN decoding as
    # above: 1004 = 1M, 2201 = 2.2k.
    "1M":      ("C17514", "0805", "extended", 2205500),
    "2.2k":    ("C17520", "0805", "extended", 3197400),
    # 1N4148W: the usual ST part.  It once read zero stock and a second
    # source (C22374707) stood in; by 2026-12-29 that one was at zero and
    # this one was back.  Same SOD-123 package and pin numbering, so the
    # two swap freely - C2099 (JSCJ) is the next one to try.
    "1N4148W": ("C81598", "SOD-123", "extended", 1173100),
    # J112, not J111 - and the difference is the whole mute design.
    # Both are the same family in the same SOT-23 with the same pinout, so
    # this costs no layout change at all.  They differ in how hard they are
    # to turn OFF: J111 is specified Vgs(off) -3.0 to -10.0 V, J112 -1.0 to
    # -5.0 V.  The gate sits at the -15 V rail when a band is unmuted and
    # the drain carries the signal, so a negative signal peak lifts the
    # channel towards the gate: Vgs(eff) = -15 - Vpeak.  At -5 V peak that
    # is -10 V, exactly the J111's worst-case turn-off voltage, and a
    # worst-case part starts conducting on peaks.  SIMULATED, at 5 kHz:
    #
    #   HIGH pk    J111 (-10 V corner)    J112 (-5 V corner)
    #   3.7 V      0.010 %                0.021 %
    #   4.6 V      2.277 %                0.006 %
    #   6.4 V      11.245 %               0.004 %
    #
    # and it happens BELOW the op-amp clipping ceiling, so the circuit
    # distorts before it runs out of headroom.  The cost is mute depth,
    # because J112 allows 50 ohm of Rds(on) against J111's 30: -45.7 dB
    # instead of -49.9 dB.  Four decibels off an already-modest mute, to
    # remove an 11 % distortion failure.  See docs/design-review.md.
    "MMBFJ112": ("C258195", "SOT-23", "extended", 18545),
    "11k":     ("C17429", "0805", "extended", 78383),
    "13k":     ("C2933304", "0805", "extended", 213066),
    "33nF":    ("C569866", "1210", "extended", 2001),
    "100nF":   ("C49678", "0805", "basic", 14609213),
    # C46550416 was here and is GONE - an LCSC keyword search for it
    # returns zero results, not a zero-stock hit, which is what an
    # end-of-lifed number looks like.  Seven designators (C0, C11-C16)
    # pointed at it, so the board was unbuildable as specified and every
    # geometric check still passed: nothing about the copper is wrong.
    # validate_fab.py now FAILS on a part it cannot find rather than
    # printing a note under thirty lines of stock figures.
    #
    # Replacement is the same package (KNSCHA, SMD D5xL5.4mm, 10uF 50V) so
    # no footprint changes, and 50 V is 3.3x the rail it sits across.
    "10uF":    ("C2858858", "CASE-D5xL5.4", "extended", 50240),
}


# --------------------------------------------------------------------------
# placement transform
#
# Every footprint below draws itself in its own local frame, at rot=0, around
# the origin.  This stack is what puts it somewhere else on the board at some
# other angle, so a footprint never has to know where it ends up.
#
# Before this existed, rotation was a per-footprint feature: fp_chip and
# fp_soic14 each open-coded their own two orientations and nothing else could
# rotate at all, which quietly made rotation un-searchable for two thirds of
# the board.  The placement engine needs to be able to turn ANY part, so the
# turning belongs here, once, rather than in each footprint N times.
#
# Text is the one thing that does not rotate: its ANCHOR moves with the part,
# but the glyphs stay upright.  That is deliberate - silkscreen is read by a
# human holding the board one way up, and sideways designators are a
# legibility regression, which is the exact defect DESIG_SIZE/LABEL_SIZE
# already exist to fix.  It also keeps text_bbox()'s width formula valid in
# board coordinates, so the courtyard math stays correct for free.
# --------------------------------------------------------------------------
_XF = [(0.0, 0.0, 0)]                 # (origin x, origin y, quarter turns)


def xf_push(ox, oy, rot):
    _XF.append((ox, oy, int(round(rot / 90.0)) % 4))


def xf_pop():
    _XF.pop()


def xf_rot():
    return _XF[-1][2]


def _xy(x, y):
    """Local footprint coordinates -> board coordinates."""
    ox, oy, q = _XF[-1]
    if q == 1:
        x, y = -y, x
    elif q == 2:
        x, y = -x, -y
    elif q == 3:
        x, y = y, -x
    return x + ox, y + oy


def _wh(w, h):
    """A quarter turn swaps a rectangle's width and height."""
    return (h, w) if _XF[-1][2] % 2 else (w, h)


# --------------------------------------------------------------------------
# primitives
# --------------------------------------------------------------------------
def pad_rect(ref, num, x, y, net, w, h, layer=TOP):
    x, y = _xy(x, y)
    w, h = _wh(w, h)
    pts = "%g %g %g %g %g %g %g %g" % (x - w / 2, y - h / 2, x + w / 2, y - h / 2,
                                       x + w / 2, y + h / 2, x - w / 2, y + h / 2)
    shapes.append("PAD~RECT~%g~%g~%g~%g~%d~%s~%s~0~%s~0~%s~~~Y"
                  % (x, y, w, h, layer, net, num, pts, gid()))
    pads.append(dict(ref=ref, num=str(num), x=x, y=y, w=w, h=h, layer=layer, net=net))


def pad_tht(ref, num, x, y, net, dia=7.0, hole=2.0):
    x, y = _xy(x, y)
    shapes.append("PAD~ELLIPSE~%g~%g~%g~%g~%d~%s~%s~%g~~0~%s~~~Y"
                  % (x, y, dia, dia, MULTI, net, num, hole / 2, gid()))
    pads.append(dict(ref=ref, num=str(num), x=x, y=y, w=dia, h=dia,
                     layer=MULTI, net=net))


def track(points, layer, width, net=""):
    points = [_xy(*p) for p in points]
    shapes.append("TRACK~%g~%d~%s~%s~%s"
                  % (width, layer, net, " ".join("%g %g" % p for p in points), gid()))


def silk_rect(x0, y0, x1, y1, w=SILK_W):
    track([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], TOPSILK, w)


def silk(x, y, s, size=DESIG_SIZE):
    x, y = _xy(x, y)
    shapes.append("TEXT~L~%g~%g~0.6~0~0~%d~~%g~%s~~~%s"
                  % (x, y, TOPSILK, size, s, gid()))


def silk_ref(x, y, s, size=DESIG_SIZE):
    """Designator text - TEXT~P so EasyEDA treats it as the component name."""
    x, y = _xy(x, y)
    shapes.append("TEXT~P~%g~%g~0.6~0~0~%d~~%g~%s~~~%s"
                  % (x, y, TOPSILK, size, s, gid()))


def _dir(dx, dy):
    """Rotate a direction by the current transform, without translating it."""
    ox, oy = _xy(0, 0)
    px, py = _xy(dx, dy)
    return px - ox, py - oy


def silk_ref_beside(box, s, size, local_dir):
    """Put a designator outside `box` (a local-frame rectangle), on the
    local side `local_dir` - but lay the text out in BOARD space.

    Rotating a part rotates its label's anchor while the glyphs stay
    upright, which means the text can end up extending back across the part
    it names.  That is not cosmetic: silkscreen reserves copper here, so a
    label lying over a pin is a pin that cannot escape.  It is exactly how
    the SOIC designator once blocked pins 13/14 and made them unroutable at
    every board size tried - and the rotation transform reintroduced it at
    other angles until this existed (verify() caught 'silk U2 sits over pad
    U2A.1').

    The side is chosen in the LOCAL frame, so a caller can say "keep this
    clear of the pin rows" once and have it stay true at every angle; where
    that lands on the board, and which way the text then has to be aligned
    to grow away from the part rather than over it, is worked out here."""
    _beside(box, s, size, local_dir, silk_ref)


def label_up(local=(0, -1)):
    """`local`, reversed where the part is turned end for end, so a label is
    always above a level part and to the right of an upright one.  Without
    it a row of resistors has its names alternately above and below."""
    return local if xf_rot() in (0, 1) else (-local[0], -local[1])


def silk_beside(box, s, size, local_dir):
    """silk_ref_beside() for a plain label rather than a designator.

    A pin name has the same problem the designator has and for the same
    reason - the anchor rotates with the part while the glyphs stay
    upright - and until this existed only the designator was protected.
    J6's four pin names sat over J6.1-J6.3 at rot 90, which cost SEED=1
    four DRC problems that had nothing to do with its layout."""
    _beside(box, s, size, local_dir, silk)


def _beside(box, s, size, local_dir, emit):
    lx0, ly0, lx1, ly1 = box
    pts = [_xy(lx0, ly0), _xy(lx1, ly0), _xy(lx1, ly1), _xy(lx0, ly1)]
    bx0, bx1 = min(p[0] for p in pts), max(p[0] for p in pts)
    by0, by1 = min(p[1] for p in pts), max(p[1] for p in pts)
    ox, oy = _dir(*local_dir)
    w, gap = 0.62 * size * len(s), 2.0
    if ox > 0.5:
        ax, ay = bx1 + gap, (by0 + by1) / 2 + 0.4 * size
    elif ox < -0.5:
        ax, ay = bx0 - gap - w, (by0 + by1) / 2 + 0.4 * size
    elif oy < -0.5:                       # above or below: centred on the box
        ax, ay = (bx0 + bx1 - w) / 2, by0 - gap
    else:
        ax, ay = (bx0 + bx1 - w) / 2, by1 + gap + size
    xf_push(0.0, 0.0, 0)
    try:
        emit(ax, ay, s, size)
    finally:
        xf_pop()


def text_bbox(sh):
    """Bounding box of a top-silk TEXT shape, or None.  Shared by the
    courtyard probe, the pre-routing keepout and the post-hoc check in
    verify(), so none of them can drift into disagreeing about what counts
    as an overlap."""
    f = sh.split("~")
    if f[0] != "TEXT" or f[7] != "3":
        return None
    w_ = 0.62 * float(f[9]) * len(f[10])
    return (float(f[2]), float(f[3]) - float(f[9]),
            float(f[2]) + w_, float(f[3]) + 0.25 * float(f[9]), f[10])


def shape_box(sh):
    """(kind, x0, y0, x1, y1) for one emitted shape, or None if it has no
    footprint on the board.  Reading the geometry back off the shapes a
    footprint actually emitted - rather than re-deriving it from the same
    constants a second time - is what stops the courtyard model and the
    drawn part from ever disagreeing.  A hand-maintained second copy is
    exactly how the dual-gang pot came to be drawn with its body hanging
    off the board edge while every check thought it fit."""
    f = sh.split("~")
    if f[0] == "PAD":
        x, y, w, h = (float(f[2]), float(f[3]), float(f[4]), float(f[5]))
        return ("pad", x - w / 2, y - h / 2, x + w / 2, y + h / 2)
    if f[0] == "TRACK":
        if int(f[2]) != TOPSILK:
            return None
        hw = float(f[1]) / 2
        cs = [float(v) for v in f[4].split()]
        xs, ys = cs[0::2], cs[1::2]
        return ("body", min(xs) - hw, min(ys) - hw, max(xs) + hw, max(ys) + hw)
    b = text_bbox(sh)
    return None if b is None else ("body", b[0], b[1], b[2], b[3])


FP_SPANS = []          # (ref, first shape index, last+1, x, y)


def fp_begin():
    return len(shapes)


def fp_end(ref, mark, x, y):
    FP_SPANS.append((ref, mark, len(shapes)) + _xy(x, y))


def part_record(ref, value, x, y, assembled, pkg):
    """BOM/CPL entry for a footprint, in board coordinates.  The anchor and
    the angle both come from the live placement transform rather than from
    the footprint's own arguments, so a part cannot be drawn at one place
    and reported at another."""
    px, py = _xy(x, y)
    PARTS[ref] = dict(value=value, x=px, y=py, rot=xf_rot() * 90,
                      assembled=assembled, pkg=pkg)


# --------------------------------------------------------------------------
# footprints - all dimensions chosen so pad centres sit on the 0.5 grid
# --------------------------------------------------------------------------
CHIP_GEOM = {"0805": (4.0, 5.6, 4.0), "1210": (5.0, 10.0, 6.0)}


def fp_chip(ref, x, y, net_of, value, kind="0805"):
    """Two-terminal chip part, drawn once in its own frame: pads left and
    right, designator underneath.  There is no `rot` argument any more -
    the placement transform turns it, so the sideways case is the same
    drawing seen from another angle rather than a second hand-written
    layout that has to be kept in step with the first."""
    _m = fp_begin()
    w, h, off = CHIP_GEOM[kind]
    for i, dx in enumerate((-off, off)):
        pad_rect(ref, i + 1, x + dx, y, net_of(ref, i + 1), w, h)
    # Below the pads, not beside them: both pads escape along +/-X, so
    # keeping the label out of those two corridors is what matters (same
    # rule that fixed the SOIC label - see fp_soic14).
    #
    # Through silk_ref_beside(), because a raw local anchor only holds at
    # the angles it was eyeballed at.  This was `silk_ref(x - 4, y - h / 2
    # - 1.5, ref)`, which is fine at 0 and 90 and puts the designator
    # squarely on top of pad 1 at 180 and 270 - the anchor rotates with the
    # part while the glyphs stay upright, so the text grows back across the
    # part it names.  That is the same defect this project has now hit
    # three times (fp_soic14, J6's pin names, and here), and it is what
    # made 180/270 look unavailable to the placer: every chip failed the
    # silk-over-own-pad probe the moment those angles were offered.
    silk_ref_beside((x - off - w / 2, y - h / 2, x + off + w / 2, y + h / 2),
                    ref, DESIG_SIZE, label_up())
    fp_end(ref, _m, x, y)
    part_record(ref, value, x, y, True, kind)


# Land patterns for the mute chain.  Drawn from IPC-7351 nominal density
# for each body, in units of 0.254 mm.  Both are among the most standard
# packages there are, which is the only reason they are hand-drawn here at
# all - CHECK THEM against the parts you actually order, exactly as the
# pot and SOIC footprints have to be checked.
#
#   SOD-123   body 2.68 x 1.60, lead 0.60      -> pad 1.20 x 1.40 @ 3.40 ctr
#   SOT-23    body 2.90 x 1.30, lead 0.45      -> pad 1.00 x 1.40 @ 2.60 row,
#                                                 1.90 between pins 1 and 2
def fp_sod123(ref, x, y, net_of, value):
    """Two-terminal diode.  Pin 1 is the ANODE, pin 2 the cathode, and the
    silk bar marks the cathode end the way the part is printed."""
    _m = fp_begin()
    pw, ph, off = 4.7, 5.5, 6.7
    for i, dx in enumerate((-off, off)):
        pad_rect(ref, i + 1, x + dx, y, net_of(ref, i + 1), pw, ph)
    silk_rect(x - 5.3, y - 3.1, x + 5.3, y + 3.1)
    track([(x + 3.0, y - 3.1), (x + 3.0, y + 3.1)], TOPSILK, SILK_W)
    # Beside the part, not "somewhere near it".  Both pads escape along
    # +/-X, so the label goes clear along Y and silk_ref_beside() keeps it
    # there at every rotation.
    silk_ref_beside((x - off - pw / 2, y - ph / 2, x + off + pw / 2,
                     y + ph / 2), ref, DESIG_SIZE, label_up())
    fp_end(ref, _m, x, y)
    part_record(ref, value, x, y, True, "SOD-123")


def fp_sot23(ref, x, y, net_of, value):
    """Three-terminal small-signal transistor.  Pins 1 and 2 share one
    side, pin 3 sits alone opposite - the JFET symbol's drain, source and
    gate in that order.

    Seen from above with pin 3 towards you, pin 1 is on the RIGHT.  It was
    drawn on the left, a mirror image of the real package, until it was
    compared with LCSC's own footprint for C258195.  A J112's drain and
    source are interchangeable, so that board would have worked - by luck."""
    _m = fp_begin()
    pw, ph, row, sep = 3.9, 5.5, 5.1, 3.7
    pad_rect(ref, 1, x + sep, y - row, net_of(ref, 1), pw, ph)
    pad_rect(ref, 2, x - sep, y - row, net_of(ref, 2), pw, ph)
    pad_rect(ref, 3, x, y + row, net_of(ref, 3), pw, ph)
    silk_rect(x - 5.7, y - 2.6, x + 5.7, y + 2.6)
    # Hand-placing this put 'Q1' straight on top of pad Q1.1 - five of the
    # six DRC problems on the first 82-footprint board were this, not
    # routing.  Same bug the SOIC designator caused when it was placed by
    # hand, and the same fix: name the box and the local side, and let
    # silk_ref_beside() work out where the text actually lands once the
    # part is rotated.
    silk_ref_beside((x - sep - pw / 2, y - row - ph / 2,
                     x + sep + pw / 2, y + row + ph / 2),
                    ref, DESIG_SIZE, (-1, 0))
    fp_end(ref, _m, x, y)
    part_record(ref, value, x, y, True, "SOT-23")


def fp_hdr(ref, n, x, y, net_of, labels=()):
    """A 0.1 inch pin header, n ways in a line.  Through-hole, so every pin
    also ties the two ground pours together wherever it lands on GND."""
    _m = fp_begin()
    pitch = 10.0                       # 2.54 mm
    dia = 7.1
    span = pitch * (n - 1)
    for i in range(n):
        px = x - span / 2 + i * pitch
        pad_tht(ref, i + 1, px, y, net_of(ref, i + 1), dia=dia, hole=3.9)
        if i < len(labels):
            # 3.4 units = 0.86 mm.  It was DESIG_SIZE - 1.2, which is
            # 0.71 mm, and validate_fab rejected all eight of them: below
            # 0.8 mm the fab will print it but nobody can read it, and a
            # connector whose pin names are unreadable is a connector you
            # will mis-wire.
            #
            # Placed BESIDE the pad rather than at a fixed local offset:
            # the offset was clear of the pads in the local frame and
            # folded back over them at rot 90, because the anchor turns
            # with the part and the glyphs do not.
            silk_beside((px - dia / 2, y - dia / 2, px + dia / 2, y + dia / 2),
                        labels[i], 3.4, (0, 1))
    silk_rect(x - span / 2 - 5, y - 5.5, x + span / 2 + 5, y + 5.5)
    silk_ref_beside((x - span / 2 - 5, y - 5.5, x + span / 2 + 5, y + 5.5),
                    ref, DESIG_SIZE, (0, -1))
    fp_end(ref, _m, x, y)
    part_record(ref, "MUTE", x, y, False, "HDR-1X%d" % n)


def fp_soic14(pkg_ref, sections, x, y, net_of):
    """SOIC-14, pins down both sides, drawn ONCE and centred on its own
    anchor.  Which way the pins escape is now the placement transform's
    business, not this function's.

    Two long-standing bugs died with the old two-branch version:

    * The rot=90 branch laid its pads out from `x` rightward, so the
      package centre landed at x+15 while the caller thought it was
      passing a centre - every "centred" SOIC was silently 15 units off.
      Here the pads straddle the anchor at every angle, by construction.
    * The designator has to stay out of the pin-escape corridors, and the
      old code had to re-derive where those were per branch (getting it
      wrong once: the label sat directly over pins 13/14's only channel,
      which made U1D.13 / U2D.13 / U2D.14 unroutable at *every* board size
      tried, for what looked for a long time like a space problem).  In
      the local frame the pins always escape along +/-X, so "above the
      body" is always clear - and rotation carries that guarantee round
      with the part.
    """
    _m = fp_begin()
    pitch, row, pw, ph = 5.0, 10.5, 6.0, 2.5
    ref = pkg_ref.split()[0]
    for i in range(7):
        pad_rect(sections[i + 1], i + 1, x - row, y + (i - 3) * pitch,
                 net_of(sections[i + 1], i + 1), pw, ph)
        n = 8 + i
        pad_rect(sections[n], n, x + row, y + (3 - i) * pitch,
                 net_of(sections[n], n), pw, ph)
    silk_rect(x - 7.5, y - 19, x + 7.5, y + 19)
    track([(x - 7.5, y - 19), (x - 4, y - 19)], TOPSILK, SILK_W)  # pin 1 corner
    # Off the END of the package, never off its sides: the pins escape
    # along local +/-X at every angle, so this is the one direction that is
    # guaranteed not to be somebody's only way out.
    silk_ref_beside((x - row - pw / 2, y - 19, x + row + pw / 2, y + 19),
                    ref, LABEL_SIZE, (0, -1))
    fp_end(ref, _m, x, y)
    part_record(pkg_ref, "MC33079", x, y, True, "SOIC-14")


def fp_elec(ref, x, y, net_of, value):
    """SMD aluminium electrolytic, D5 x L5.4 mm - KNSCHA RVT, LCSC C2858858.

    Land pattern from that part's own datasheet ("Recommended Land Size",
    size 5): pads X = 1.6 mm wide by Y = 3.0 mm long with a = 1.4 mm
    between them, so 3.0 mm centre to centre.  Drawn on the 0.5-unit grid
    as 6.5 x 12.0 units at +/-6.0, which lands the gap at 1.397 mm.

    It was 2.03 x 2.54 mm pads on 4.32 mm centres - 1.3 mm too far apart,
    which is more than the whole terminal is long.  The can's leads would
    not have reached its own pads.  Nothing could catch it: a footprint is
    self-consistent whatever its dimensions, and every clearance and
    connectivity check passes on a part that cannot be soldered.
    """
    _m = fp_begin()
    for i, dx in enumerate((-6.0, 6.0)):
        pad_rect(ref, i + 1, x + dx, y, net_of(ref, i + 1), 6.5, 12.0)
    n, r = 20, 10.0
    track([(x + r * math.cos(2 * math.pi * i / n),
            y + r * math.sin(2 * math.pi * i / n)) for i in range(n + 1)],
          TOPSILK, SILK_W)
    silk_ref_beside((x - 12.5, y - r, x + 12.5, y + r), ref, DESIG_SIZE,
                    label_up())
    # Raised, so that a trace can leave the pad straight ahead.
    up = y + 7 * label_up()[1]
    silk_beside((x - r, up - 1, x + r, up + 1), "+", DESIG_SIZE, (-1, 0))
    fp_end(ref, _m, x, y)
    part_record(ref, value, x, y, True, "CASE-D5xL5.4")


def fp_pads(ref, x, y, net_of, n=3, label="", horiz=False, names=None):
    _m = fp_begin()
    for i in range(n):
        px, py = (x + i * 10.0, y) if horiz else (x, y + i * 10.0)
        pad_tht(ref, i + 1, px, py, net_of(ref, i + 1))
        if names and i < len(names):
            lax = px - 0.31 * LABEL_SIZE * len(names[i])   # centred, per text_bbox's own width formula
            lay = py + 9.5 if horiz else py + 1.6
            silk(lax, lay, names[i], LABEL_SIZE)
    if horiz:
        silk_rect(x - 5, y - 5, x + (n - 1) * 10 + 5, y + 5)
        rlax, rlay = x - 5, y - 7.5
    else:
        silk_rect(x - 5, y - 5, x + 5, y + (n - 1) * 10 + 5)
        rlax, rlay = x + 6.5, y - 2
    if n == 1:                 # a test point: named above, like the chips
        rlax, rlay = x - 0.31 * DESIG_SIZE * len(ref), y - 6.5
    silk_ref(rlax, rlay, ref, DESIG_SIZE if n == 1 else LABEL_SIZE)
    fp_end(ref, _m, x, y)
    part_record(ref, label or ref, x, y, False, "THT-PAD")


def fp_term(ref, x, y, net_of, n=2, names=None):
    """Screw terminal block, 3.5 mm pitch (14 units = 3.556 mm; the 1.1 mm
    holes absorb the difference).  Wire entry faces the board edge."""
    _m = fp_begin()
    # Centred on the anchor, so turning the block to face a different board
    # edge pivots it about its own middle instead of swinging it away by
    # its own length.
    x0 = x - (n - 1) * 7.0
    for i in range(n):
        px = x0 + i * 14.0
        pad_tht(ref, i + 1, px, y, net_of(ref, i + 1), dia=8.0, hole=4.3)
        if names and i < len(names):
            silk(px - 0.31 * LABEL_SIZE * len(names[i]), y + 15,
                 names[i], LABEL_SIZE)
    x1 = x0 + (n - 1) * 14.0
    silk_rect(x0 - 7, y - 16, x1 + 7, y + 10)
    for i in range(n):                        # wire-entry throats, facing -Y
        silk_rect(x0 + i * 14.0 - 4, y - 14, x0 + i * 14.0 + 4, y - 8)
    # Behind the block, away from the wire entry, so the designator is
    # still readable with wires landed in it.
    silk_ref_beside((x0 - 7, y - 16, x1 + 7, y + 16.5), ref, LABEL_SIZE,
                    (0, 1))
    fp_end(ref, _m, x, y)
    part_record(ref, "TB-%dP-3.5" % n, x, y, False, "TB-%dP-3.5" % n)


def fp_pot(pkg_ref, gang_a, gang_b, x, y, net_of):
    """Board-mount 9 mm dual-gang pot: Alps RK097121T / RK097122T.

    Geometry from the Alps RK097 catalogue's own PCB hole drawing (the
    "1轴2联 带锁紧装置" row): SIX ø1 mm holes on a 2.5 mm grid - three per
    gang at 2.5 mm, the two gangs 2.5 mm apart - in a body 9.5 mm wide.

    This footprint was wrong until that drawing was read, and wrong in the
    way that scraps a board rather than the way a checker catches: it drew
    three pins at 5.08 mm and the gangs 5.08 mm apart, so BOTH pitches were
    double and the part would not have fitted its own holes.  Nothing in
    the DRC could see it, because a footprint is self-consistent whatever
    its dimensions.
    
    It is the same error that was already found and fixed once here, on the
    single-gang footprint, which had been copied FROM this one.  Fixing the
    copy and leaving the original is a lesson in its own right: when a
    hand-drawn dimension turns out wrong, check everything that shares its
    provenance, not just the part that reported the symptom.
    No locating-boss holes are drawn - see the note beside POT_BOSSES.

    Body width here (52 units) is NOT the same number as the single-gang
    RK097 footprint's (37 units, see fp_pot_single) - a first pass tried
    that, reasoning "same mechanical family, same diameter," and it was
    wrong: this pattern's own pads sit on a 5.08 mm pitch (40 units,
    pin-to-pin) against RK097's 2.5 mm, so it is a physically bigger part,
    not the same body with more elements stacked inside, and a 37-unit
    body doesn't even reach the outer pads. 52 units keeps the same margin
    beyond the pad row (6 units, matching CLEAR + a bit) that the original
    circle-based courtyard did, before this session tightened it to
    something that turned out too small. Height still extrapolates the
    single-gang footprint's per-gang top/bottom margins across both rows,
    since no verified *dual*-gang drawing was found either way.
    """
    _m = fp_begin()
    # 2.5 mm BOTH WAYS - three pins per gang at 2.5 mm, and the two gangs
    # 2.5 mm apart.  Drawn at 2.54 (10 units) so the pads land on the
    # routing grid, the same 0.04 mm/pitch slop the single-gang footprint
    # already absorbs in its 1.2 mm holes.
    for i, dx in enumerate((-10.0, 0.0, 10.0)):
        pad_tht(gang_a, i + 1, x + dx, y, net_of(gang_a, i + 1), dia=7.0, hole=4.7)
        pad_tht(gang_b, i + 1, x + dx, y + 10.0, net_of(gang_b, i + 1),
                dia=7.0, hole=4.7)
    # Same 9.5 mm WIDTH as the single-gang part, 2.5 mm deeper.  The
    # datasheet front view gives 9.5 mm for both, and the side views differ
    # by exactly 2.5 mm overall (20.75 single, 23.25 dual) - which is the
    # gang spacing, not extra width.  This used to be 52 units wide on the
    # reasoning that a 5.08 mm pin pitch made it "a physically bigger
    # part"; the pitch was wrong, so the width was too.
    bx0, by0, bx1, by1 = x - 18.5, y - 8, x + 18.5, y + 30
    silk_rect(bx0, by0, bx1, by1)
    flay = by0 - 3
    ftext = "HIGH/MID" if pkg_ref == "VR1" else "MID/LOW"
    rng = RANGES.get(pkg_ref)
    if rng:
        # Its own row, at a smaller size, deliberately narrower than the
        # 52-unit body.  Appending it to the function label instead was
        # tried and cost 15 mm of board height: the footprint's bounding
        # box is PROBED from the shapes it emits, silk included, so a label
        # wider than the part makes the part wider, and five of them on a
        # fixed panel pitch then shove the whole row apart.  Silkscreen is
        # not decoration here in more ways than one.
        silk(bx0, flay - 8, rng, LABEL_SIZE - 1.4)
        silk(bx0, flay - 15, ftext, LABEL_SIZE)
    else:
        silk(bx0, flay - 8, ftext, LABEL_SIZE)
    silk_ref(bx0, flay, pkg_ref, LABEL_SIZE)
    fp_end(pkg_ref, _m, x, y + 10)
    part_record(pkg_ref, "20k dual", x, y + 10, False, "POT-9MM-DUAL")


def fp_pot_single(ref, x, y, net_of, label):
    """Single-gang volume pot: Alps RK097111080R, LCSC C470577 - the real
    part chosen for this board (see docs/pcb-notes-smd.md), not a generic
    stand-in.  Pad AND body geometry both pulled from LCSC/EasyEDA's own
    footprint for this exact part number (its `/api/products/C470577/svgs`
    PCB-layer drawing, viewed directly as a rendered PNG, not just parsed
    as raw coordinates): 3 terminals on a 2.5 mm pitch, ~1.9 mm pad,
    ~1.2 mm hole - drawn here on 2.54 mm (0.1 in), the nearest 0.5-unit
    grid point, absorbing the same sub-0.1 mm slop the dual-gang footprint
    already does between its real 5.00 mm pitch and its drawn 5.08 mm.

    The body is a compact ~9.5 x 7 mm rectangle sitting mostly *above* the
    pad row, not the ~17 mm circle drawn here previously - that circle was
    two independent guesses stacked on each other (the dual-gang
    footprint's pitch AND an AliExpress-listing body size), and both were
    wrong: the real part's actual drawing is nothing like a circle, and is
    barely bigger than the pad row itself. No locating-boss holes: Alps'
    own product page doesn't show anti-rotation pegs for this size/torque
    class. Still worth a last check against the datasheet before ordering.
    """
    _m = fp_begin()
    for i, dx in enumerate((-10.0, 0.0, 10.0)):
        pad_tht(ref, i + 1, x + dx, y, net_of(ref, i + 1), dia=7.5, hole=4.7)
    bx0, by0, bx1, by1 = x - 18.5, y - 8, x + 18.5, y + 20
    silk_rect(bx0, by0, bx1, by1)
    flay = by0 - 3
    silk(bx0, flay - 8, label, LABEL_SIZE)
    silk_ref(bx0, flay, ref, LABEL_SIZE)
    fp_end(ref, _m, x, y)
    # The VALUE comes from the netlist, not from here.  It was the literal
    # "10k log" for every single-gang pot, which is right for VR3-VR5 and
    # wrong for VR6: the master volume is a 50k, as the schematic and both
    # circuit documents say.  Nothing caught it because a hand-soldered
    # part's value reaches no check - it is not in the BOM the fab is sent.
    part_record(ref, VALUE.get(ref, "10k log"), x, y, False, "POT-9MM-SINGLE")


def fp_switch_ra(ref, x, y, net_of, label):
    """Right-angle push-lock DPDT mute button: G-Switch PS-22E05,
    LCSC C2848949.  Geometry from G-Switch's own outline drawing
    (PS-22E05 rev X1, 2016-05-29), the P.C.B LAYOUT / BOTTOM VIEW panel:

        6 signal pins   0.8 mm holes, 2 x 3 on a 2.5 mm grid
        2 mounting lugs 1.3 mm holes, 4.0 mm apart across,
                        11.4 mm apart along, diagonally opposite
        body            12.0 x 6.6 mm, 11.9 mm tall
        plunger         10.3 mm proud of the body at rest,
                        3.5 mm total travel, 2.2 mm to latch

    Drawn on 2.54 mm rather than the datasheet's 2.5, which is the same
    sub-0.1 mm slop fp_pot_single already absorbs: 0.08 mm accumulated
    across the pin field against a 0.86 mm hole on a 0.5 x 0.6 mm pin.
    Everything then stays on the 0.5-unit grid the rest of this file uses.

    +y is the panel.  The three pin ROWS run along that axis, so pins 5/6
    sit at the plunger end and 1/2 at the far end, with the two commons
    (4 = pole A, 3 = pole B) in the middle - which is what the datasheet's
    schematic panel shows, its middle pair drawn as the filled contacts.

    The outline is the real 12 x 6.6 mm body, drawn as four tracks with
    the end caps broken around the lug pads rather than run across them.
    It is smaller than the courtyard the probe derives, because the lug
    pads reach ~0.8 mm further out than the plastic does; that is the
    right way round, since it is the pads that need board under them.
    """
    _m = fp_begin()
    # pole A at -x (pins 1/4/5), pole B at +x (pins 2/3/6); far end at -y
    for num, px, py in ((1, -5.0, -10.0), (4, -5.0, 0.0), (5, -5.0, 10.0),
                        (2, 5.0, -10.0), (3, 5.0, 0.0), (6, 5.0, 10.0)):
        pad_tht(ref, num, x + px, y + py, net_of(ref, num), dia=6.0, hole=3.4)
    # The frame lugs.  They take the push, so they are soldered, and they
    # are on GND - see the note in gen_schematic.switch_dpdt() about
    # checking that the frame really is isolated from the contacts.
    for num, px, py in ((8, -8.0, 22.5), (7, 8.0, -22.5)):
        pad_tht(ref, num, x + px, y + py, net_of(ref, num), dia=8.0, hole=5.2)
    bx0, by0, bx1, by1 = x - 13.0, y - 23.5, x + 13.0, y + 23.5
    track([(bx0, by0), (bx0, by1)], TOPSILK, SILK_W)
    track([(bx1, by0), (bx1, by1)], TOPSILK, SILK_W)
    track([(x - 3.0, by1), (bx1, by1)], TOPSILK, SILK_W)
    track([(bx0, by0), (x + 3.0, by0)], TOPSILK, SILK_W)
    # Designator nearest the body and the band name above it, and the pots
    # follow suit.  The checker found the reason: lug pad 7
    # straddles the rear body edge, so the line nearest the body has only
    # ~16 units of clear width before it runs into copper.  "SW1" fits
    # there and "MUTE HI" does not (verify(): "silk 'MUTE HI' sits over
    # pad SW1.7").  The second line is past the pad and can be as long as
    # it likes.
    silk_ref(bx0, by0 - 3, ref, LABEL_SIZE)
    silk(bx0, by0 - 11, label, LABEL_SIZE)
    fp_end(ref, _m, x, y)
    part_record(ref, "DPDT LOCK", x, y, False, "SW-PS22E05")


POT_BOSSES = []          # non-plated locating holes, filled in at placement


# --------------------------------------------------------------------------
# footprint probing
#
# The placement search needs to know how big each part is and where its pads
# sit, at every angle it might be turned to - before anything is committed to
# the board.  Rather than write that down a second time (a second copy is how
# the pot body ended up hanging over the board edge while every check thought
# it fit), each footprint is DRAWN into the live buffers at the origin, the
# geometry is read back off the shapes it actually emitted, and the buffers
# are wound back.  The model is therefore the drawing, by construction.
# --------------------------------------------------------------------------
SILK_ON_PAD = []


def probe(draw, rot):
    """Run `draw` at the origin, rotated by `rot`, and return what it drew
    without leaving any of it behind."""
    m_sh, m_pd, m_sp = len(shapes), len(pads), len(FP_SPANS)
    known = set(PARTS)
    xf_push(0.0, 0.0, rot)
    try:
        draw()
    finally:
        xf_pop()
    my_shapes, my_pads = shapes[m_sh:], [dict(p) for p in pads[m_pd:]]
    boxes = [b for b in (shape_box(s) for s in my_shapes) if b]
    del shapes[m_sh:]
    del pads[m_pd:]
    del FP_SPANS[m_sp:]
    for k in set(PARTS) - known:
        del PARTS[k]

    # A label over one of its own pads is a defect, and it is a fact about
    # the FOOTPRINT at that angle - not about where the placer happened to
    # put the part.  verify() catches it, but only for the angles one board
    # actually used, which made it a lottery: J6's pin names sat over J6.1
    # -J6.3 at two of the four rotations and nothing said so until a seed
    # picked one of them (SEED=1 lost four of its eight DRC problems to it).
    # The probe already draws every footprint at every allowed angle, so
    # this is where the question can be asked once and answered for all of
    # them.
    for _t in (text_bbox(sh) for sh in my_shapes):
        if _t is None:
            continue
        _sx0, _sy0, _sx1, _sy1, _txt = _t
        for _pd in my_pads:
            if (_sx0 < _pd["x"] + _pd["w"] / 2 and _pd["x"] - _pd["w"] / 2 < _sx1
                    and _sy0 < _pd["y"] + _pd["h"] / 2
                    and _pd["y"] - _pd["h"] / 2 < _sy1):
                SILK_ON_PAD.append("silk '%s' sits over pad %s.%s at rot %d"
                                   % (_txt, _pd["ref"], _pd["num"], rot))
                break

    body = [b[1:] for b in boxes if b[0] == "body"]
    x0 = min(b[1] for b in boxes) - CLEAR
    y0 = min(b[2] for b in boxes) - CLEAR
    x1 = max(b[3] for b in boxes) + CLEAR
    y1 = max(b[4] for b in boxes) + CLEAR
    return dict(box=(x0, y0, x1, y1), body=body,
                pads=[(p["ref"], p["num"], p["net"], p["x"], p["y"],
                       p["w"], p["h"]) for p in my_pads])


# ==========================================================================
#  netlist and placement
# ==========================================================================
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SLUG = "esp-p148-3way-crossover-retuned-quad-smd"
netdoc = json.load(open(os.path.join(ROOT, "docs", "netlist-%s.json" % SLUG)))
PIN_NET = {}
for name, members in netdoc["nets"].items():
    for m in members:
        r, _, n = m.rpartition(".")
        PIN_NET[(r, n)] = name


def N(ref, num):
    return PIN_NET.get((ref, str(num)), "")


VALUE = {r: netdoc["parts"][r]["value"] for r in netdoc["parts"]}


def _compact_range(text):
    """'195 Hz - 1.03 kHz' -> '195Hz-1.03kHz'.  Silkscreen space is
    routing space, so the spaces come out."""
    return (text.split("(")[0].strip()
            .replace(" Hz", "Hz").replace(" kHz", "kHz").replace(" - ", "-"))


# What each frequency pot actually sweeps, taken from the netlist rather
# than written out again here.  A knob marked only "HIGH/MID" tells you
# which crossover it is and nothing about where you can put it; the range
# is the part a person setting the board up needs.  Reading it from the
# netlist means a retune cannot leave the silkscreen lying.
RANGES = {k: _compact_range(v) for k, v in netdoc.get("ranges", {}).items()}

# ==========================================================================
#  layout
#
#  BOARD SIZE IS AN OUTPUT OF THIS SECTION, NOT AN INPUT TO IT.
#
#  For most of this project's history it was the other way round: BOARD_W and
#  BOARD_H were constants, everything else was positioned inside them, and
#  when a net would not route the board was made bigger until it did.  That
#  procedure cannot fix a layout problem - it can only find a size large
#  enough to hide one - and every time it was reached for here the real cause
#  turned out to be structural: pot spacing, route order, a long-haul net, a
#  silkscreen label parked in a pin-escape corridor.  See CLAUDE.md.
#
#  So: arrange the parts on open canvas, optimising for the things that
#  actually decide whether a board routes, then draw the outline around the
#  answer.  tools/place.py has the search; this section says what the parts
#  are, which of them may turn, and which are pinned by something real.
# ==========================================================================
U1S = {1: "U1A", 2: "U1A", 3: "U1A", 4: "U1A", 5: "U1B", 6: "U1B", 7: "U1B",
       8: "U1C", 9: "U1C", 10: "U1C", 11: "U1A", 12: "U1D", 13: "U1D", 14: "U1D"}
U2S = {1: "U2A", 2: "U2A", 3: "U2A", 4: "U2A", 5: "U2B", 6: "U2B", 7: "U2B",
       8: "U2C", 9: "U2C", 10: "U2C", 11: "U2A", 12: "U2D", 13: "U2D", 14: "U2D"}
# U3 is the output-buffer quad.  Its supply pins belong to section D, not
# section A: D is the spare, and it is the one drawn with room around it on
# the schematic sheet for the rail labels.
U3S = {1: "U3A", 2: "U3A", 3: "U3A", 4: "U3D", 5: "U3B", 6: "U3B", 7: "U3B",
       8: "U3C", 9: "U3C", 10: "U3C", 11: "U3D", 12: "U3D", 13: "U3D",
       14: "U3D"}
SOIC_SECTIONS = {"U1": U1S, "U2": U2S, "U3": U3S}

# Mute chain part classes.  Kept as explicit sets rather than inferred
# from the value, because a JFET and a diode are both "not a resistor" and
# guessing between them by designator prefix is how C0 nearly became an
# 0805 (see ELECTRO).
JFETS = sorted(r for r in VALUE if VALUE[r] == "MMBFJ112")
DIODES = sorted(r for r in VALUE if VALUE[r] == "1N4148W")
# The LED loom, and only if the schematic was built with the indicators
# (MUTE_LEDS=0 drops R37-R39 and J6 and parallels the button's second pole
# onto the first instead).  Read from the netlist rather than asserted
# here, so the board cannot disagree with the sheet about what exists.
HEADERS = {"J6": 4} if "J6" in VALUE else {}

TERMS = {
    "J2": dict(n=2, names=["IN", "GND"]),
    "J1": dict(n=3, names=["+15", "GND", "-15"]),
    "J5": dict(n=2, names=["LOW", "GND"]),
    "J4": dict(n=2, names=["MID", "GND"]),
    "J3": dict(n=2, names=["HI", "GND"]),
}

# Front panel, left to right: LOW ... HIGH, each band's volume trim beside
# the frequency pot it belongs to.  Order is a stated preference; the row
# being one uniformly-pitched line along one edge is a mechanical
# requirement (it is the panel), so these five are a rigid group as far as
# the search is concerned and only move together.
# Master volume on the left-hand end, then LOW -> HIGH as before.  It is a
# different KIND of control - it sets listening level, where the other five
# set the crossover - so it sits at one end rather than in among them.
# Each band's mute button sits immediately to the LEFT of the volume pot
# it mutes, so the two controls for a band read as a pair and the frequency
# pots separate the bands:
#
#   MASTER | LOW-mute LOW-VOL | LOW/MID | MID-mute MID-VOL | MID/HIGH |
#   HIGH-mute HIGH-VOL
#
# The offsets are explicit rather than k * PANEL_PITCH because the row is
# no longer uniform: a knob needs 20.3 mm of edge to itself and a button
# needs far less, so pricing the buttons at the knob pitch would have cost
# 30 mm of board for nothing.  See SWITCH_PITCH.
PANEL_ORDER = ["VR6", "SW3", "VR5", "VR2", "SW2", "VR4", "VR1", "SW1", "VR3"]
PANEL = list(PANEL_ORDER)
SWITCHES = ["SW1", "SW2", "SW3"]
SWITCH_LABEL = {"SW1": "MUTE HI", "SW2": "MUTE MID", "SW3": "MUTE LO"}
# The three output terminals are a row of their own, in the same LOW -> HIGH
# order as the panel, so each output block sits above the volume pot that
# feeds it.  Left free, they scattered to three different board edges -
# which costs nothing the optimiser can measure and is horrible to wire.
# The REAR row: everything that takes wire from off-board, in one line
# along the opposite edge from the panel, pinned exactly like the panel is.
#
# Both rows are pinned because their positions are not really a search
# problem - a pot has to be at the panel and a screw terminal has to be at
# an edge - and because a pinned row is the only thing that can define the
# PLANE the board edge sits behind.  Leaving the terminals free produced
# exactly what you would expect: J2, the INPUT, ended up on the bottom-left
# corner of the board facing across it, on the same edge as the panel.
#
# Left to right, and each x is borrowed from the panel row so the two line
# up: J2 above MASTER (the input feeds the master volume, so that is the
# short net), each output above the volume pot that feeds it, and J1 in
# the largest gap left - mid-board, which is also the shortest average
# distance from the power terminal to the three ICs, and a long way from
# the input.
# Left to right: line in, the three outputs together, power.  The outputs
# used to be split by the power block (IN, LOW, PWR, MID, HIGH), which put
# the mains-side wiring in the middle of the audio-side wiring and made
# three amplifier looms fan out around it.  Grouped, they read LOW -> MID
# -> HIGH, the same order the front panel uses, and power sits at the far
# end from the input where its loom cannot run alongside the one signal
# that has no gain in front of it yet.
REAR = ["J2", "J5", "J4", "J3", "J1"]
POT_GANGS = {"VR1": ("VR1A", "VR1B"), "VR2": ("VR2A", "VR2B")}
POT_LABEL = {"VR3": "HIGH VOL", "VR4": "MID VOL", "VR5": "LOW VOL",
             "VR6": "MASTER"}
# 80 units = 20.3 mm between knob centres.  This is a human-factors number,
# not a routing one: a knob for a 6 mm shaft is typically 15-20 mm across,
# so anything much under 20 mm pitch has adjacent knobs touching and the
# outer ones unusable.  The pot COURTYARDS would allow ~58 units (14.7 mm),
# which is why this cannot be left to the optimiser to discover - it has no
# model of the thing that actually sets the limit, which is fingers.
PANEL_PITCH = float(os.environ.get("PANEL_PITCH", 80))
# 56 units = 14.2 mm from a knob centre to the button beside it, which is
# the same kind of number as PANEL_PITCH and set by the same thing: the
# gap left between two knobs with a button between them is
# 2 * SWITCH_PITCH - knob_diameter, so 56 leaves 10.4 mm of finger room
# either side of an 18 mm knob.  The COURTYARDS would allow 34 units, and
# the plunger itself is 2.8 mm square, so as with PANEL_PITCH this cannot
# be left to the optimiser - it has no model of a fingertip.
SWITCH_PITCH = float(os.environ.get("SWITCH_PITCH", 56))

# Knob-to-knob gaps get PANEL_PITCH; any gap with a button on one side of
# it gets SWITCH_PITCH.
PANEL_X = {}
_x = 0.0
for _i, _ref in enumerate(PANEL_ORDER):
    if _i:
        _pair = (PANEL_ORDER[_i - 1], _ref)
        _x += (SWITCH_PITCH if any(_r in SWITCH_LABEL for _r in _pair)
               else PANEL_PITCH)
    PANEL_X[_ref] = _x
PANEL_WIDTH = _x

# Three short lines, not two long ones.  The title is a real keepout (silk
# reserves top copper), so a 130-unit-wide bar is a bar across whatever part
# of the board it lands on - the placement search, having no wirelength
# reason to put it anywhere in particular, parked the two-line version
# straight across the middle.  Squarer text tucks into a corner instead.
# (text, letter height, baseline)
TITLE_LINES = [("ESP P148", 14.0, 0.0),
               ("3-WAY VARIABLE CROSSOVER", 5.0, 11.0),
               ("RETUNED QUAD SMD - ONE CHANNEL", 3.8, 18.5),
               ("%s / %s" % (RANGES.get("VR1", ""), RANGES.get("VR2", "")),
                3.8, 25.0)]

# Electrolytics are identified by VALUE, not by designator.  C0 used to be
# the only one and was named explicitly; the board now also has bulk supply
# decoupling and per-output DC blocking, all the same 10 uF part, and a
# hardcoded "C0" would have silently placed those as 0805 chip caps.
# A LIST, sorted - not a set.  This is iterated below to assign rotations,
# and a set of strings iterates in an order that changes with Python's
# per-process hash seed.  That changed the order parts were added to ROTS,
# which changed their indices, which changed the sequence of random moves
# the annealer made: the same SEED gave a different board on about one run
# in three.  A search is worthless if its results do not reproduce.
ELECTRO = sorted(r for r in VALUE if VALUE[r] == "10uF")
CHIPS = {r: ("1210" if VALUE[r] == "33nF" else "0805")
         for r in VALUE if (r.startswith("R") or
                            (r.startswith("C") and r not in ELECTRO))
         and r not in JFETS and r not in DIODES}

# Board-edge clearance for parts, and how far in from the corner each
# mounting hole sits.
EDGE = 5.0
MOUNT_R = 12.6 / 2                    # 3.2 mm hole, i.e. clearance for M3
BOSS_R = 4.5
# 14 units = 3.56 mm from each edge, which leaves 1.96 mm of FR4 between
# the hole and the board outline.  It was 9.0, giving 0.69 mm - inside
# every fab limit (JLCPCB wants 0.3 mm hole-to-outline) and wrong anyway:
# 0.69 mm of FR4 is what cracks when someone tightens an M3 screw, and a
# 7 mm washer or standoff centred 2.29 mm in overhangs the board by
# 1.2 mm on two sides, so it cannot sit flat.  This is the failure mode
# design-review.md exists for - passes every automated check, breaks in
# the hand.  Env-settable so the trade can be re-measured; it is in
# _place_key(), so changing it invalidates the cached placement.
MOUNT_INSET = float(os.environ.get("MOUNT_INSET", 14.0))
MOUNT_KEEP = MOUNT_R + CLEAR + MAX_W / 2


def boxes_overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def draw_title():
    for _line, _size, _dy in TITLE_LINES:
        silk(0, _dy, _line, _size)


def drawer(ref):
    """A zero-argument callable that draws `ref` at the local origin.  The
    placement transform is what decides where 'the origin' actually is, so
    nothing below needs to know its own position."""
    if ref in SOIC_SECTIONS:
        return lambda: fp_soic14(ref, SOIC_SECTIONS[ref], 0, 0, N)
    if ref in TERMS:
        return lambda: fp_term(ref, 0, 0, N, **TERMS[ref])
    if ref in HEADERS:
        return lambda: fp_hdr(ref, HEADERS[ref], 0, 0, N,
                              ["LD1", "LD2", "LD3", "GND"])
    if ref in JFETS:
        return lambda: fp_sot23(ref, 0, 0, N, VALUE[ref])
    if ref in DIODES:
        return lambda: fp_sod123(ref, 0, 0, N, VALUE[ref])
    if ref in ELECTRO:
        return lambda: fp_elec(ref, 0, 0, N, VALUE[ref])
    if ref in ("TP1", "TP2"):
        return lambda: fp_pads(ref, 0, 0, N, n=1, label=ref)
    if ref in POT_GANGS:
        return lambda: fp_pot(ref, POT_GANGS[ref][0], POT_GANGS[ref][1], 0, 0, N)
    if ref in POT_LABEL:
        return lambda: fp_pot_single(ref, 0, 0, N, POT_LABEL[ref])
    if ref in SWITCH_LABEL:
        return lambda: fp_switch_ra(ref, 0, 0, N, SWITCH_LABEL[ref])
    if ref == TITLE_REF:
        return draw_title
    return lambda: fp_chip(ref, 0, 0, N, VALUE[ref], CHIPS[ref])


# The title block is a part.  It occupies board area, it has to not sit on
# top of anything, and - like every other piece of silkscreen here - a
# trace cannot run under it (see the silk keepout in the routing section).
# Treating it as furniture that gets dropped in afterwards is how it ended
# up overlapping the pot outlines on the previous board.
TITLE_REF = "#TITLE"

# A two-pad part at 180 degrees is the SAME SHAPE as at 0 - same courtyard,
# same box, same escape demand, pads in the same two places - so 180 reads
# like a wasted search dimension, and for most of this project's life both
# the chip passives and the electrolytics were given only (0, 90).
#
# That is wrong, and the reason is not geometric.  The two pads carry
# DIFFERENT NETS.  Turning the part end for end moves each net's terminal
# by the full pad pitch, and where the two neighbours it wires to sit on
# opposite sides of it, the difference between the two orientations is
# whether the traces leave straight out of each end or have to cross and
# wrap around the body to get where they are going.  Half-perimeter is
# computed from PAD positions (`_net_rect`), so the cost model can see
# this perfectly well - the option was simply not in `rot_opts` for it to
# propose.
#
# Measured on the board this was found on (SEED=41, 147.3 x 68.3 mm): 9 of
# the 61 two-pad parts sat the wrong way round, together costing 30.5 mm of
# half-perimeter - about 1% of the board total, but concentrated, and the
# two worst were the output DC-blocking caps C14 and C15 at 6.1 mm each.
# Both had the trace to the part on their RIGHT leaving from their LEFT pad.
#
# WHERE to offer it is the part that had to be measured.  Handing 180/270
# to the anneal for every chip on the board makes boards that are tighter
# and route worse - twelve seeds, ranking config, mean 12.3 DRC problems
# against 7.3, with the placements visibly shorter - which is the same
# trade this project has now lost four times (MOVES, RESTARTS, W_FILL
# twice).  So the angles go to `flip_rots`: the anneal never proposes them
# and its trajectory is bit-for-bit what it was, and place.flip_pass()
# turns the parts that pay once the anneal has finished.
#
#   FLIP_ROT=0  (0, 90) and no polish - the behaviour this replaced
#   FLIP_ROT=1  180/270 in the anneal's own move set
#   FLIP_ROT=2  180/270 for the polish pass only (default)
_FLIP_MODE = os.environ.get("FLIP_ROT", "2")
_TWO_PAD_ROTS = (0, 90, 180, 270) if _FLIP_MODE == "1" else (0, 90)
_TWO_PAD_FLIP = (180, 270) if _FLIP_MODE == "2" else ()
FLIP_ROTS = {}

ROTS = {}
for _r in SOIC_SECTIONS:
    ROTS[_r] = (0, 90, 180, 270)      # which way the 14 pins escape
for _r in TERMS:
    # Rot 0 faces -y, which is the rear edge.  The rear row is pinned, so
    # there is nothing left to search here: a screw terminal in that row
    # faces off the back of the board and no other angle is a candidate.
    ROTS[_r] = (0,) if _r in REAR else (0, 90, 180, 270)
for _r in ELECTRO:
    ROTS[_r] = _TWO_PAD_ROTS
    FLIP_ROTS[_r] = _TWO_PAD_FLIP
for _r in JFETS + DIODES:
    ROTS[_r] = (0, 90, 180, 270)
for _r in HEADERS:
    ROTS[_r] = (0, 90, 180, 270)     # panel loom, so any edge will do
ROTS["TP1"] = ROTS["TP2"] = (0,)      # single round pad - rotation is a no-op
ROTS[TITLE_REF] = (0,)
for _r in PANEL:
    ROTS[_r] = (0,)                   # shafts and plungers all face the panel
for _r in CHIPS:
    ROTS[_r] = _TWO_PAD_ROTS
    FLIP_ROTS[_r] = _TWO_PAD_FLIP

GEOM = {ref: {rot: probe(drawer(ref), rot)
              for rot in tuple(rots) + tuple(FLIP_ROTS.get(ref, ()))}
        for ref, rots in ROTS.items()}
# Every footprint has now been drawn at every angle the placer may pick, so
# any label-over-own-pad is knowable here, before a single part is placed.
if SILK_ON_PAD:
    raise SystemExit("footprint silkscreen defects:\n  " +
                     "\n  ".join(SILK_ON_PAD))

POT_W = max(GEOM[r][0]["box"][2] - GEOM[r][0]["box"][0] for r in PANEL)
PANEL_SPAN = PANEL_WIDTH + POT_W

# The panel row is a line of controls that all have to reach the same
# panel, and they are not the same depth: the switch's mounting-lug pads
# reach ~0.8 mm further forward than a pot's body does.  Line the
# COURTYARD FRONTS up rather than the pad rows, so the board edge lands in
# one place and every body face sits against the panel together.  Doing it
# from the probed geometry means a footprint change carries through
# instead of quietly leaving one control short of the edge.
_PANEL_FRONT = max(GEOM[r][0]["box"][3] for r in PANEL)
PANEL_Y = {r: _PANEL_FRONT - GEOM[r][0]["box"][3] for r in PANEL}

# The rear row, laid out the same way and for the same reasons: x borrowed
# from the panel row so the two line up, y aligned on the parts' BACK faces
# so the row presents one flat plane to the rear edge.  The row's absolute
# depth is not set here - it is a rigid group, and the anneal slides it in
# until the parts between the two rows stop it.  Board height stays an
# OUTPUT; what is fixed is that nothing may be outside either row.
REAR_X = {"J2": PANEL_X["VR6"],                     # line in, far left
          "J5": PANEL_X["VR2"], "J4": PANEL_X["VR4"],  # LOW, MID, HIGH -
          "J3": PANEL_X["VR1"],                        # adjacent, in order
          "J1": PANEL_X["VR3"]}                        # power, far right
_REAR_BACK = min(GEOM[r][0]["box"][1] for r in REAR)
REAR_Y = {r: -170.0 + (_REAR_BACK - GEOM[r][0]["box"][1]) for r in REAR}

_parts = []
for _ref, _rots in ROTS.items():
    _parts.append(place.Part(
        _ref, GEOM[_ref], _rots, flip_rots=FLIP_ROTS.get(_ref, ()),
        group=("panel" if _ref in PANEL else
               "rear" if _ref in REAR else None),
        # Screw terminals take wire from off-board, so their entry side has
        # to face out; the panel row has to be the panel.  Both are real
        # mechanical constraints, and both are expressed the same way: name
        # the local-frame direction that must stay clear all the way to the
        # board edge, and let rotation carry it round with the part.
        outward=(0, 1) if _ref in PANEL else ((0, -1) if _ref in TERMS else None)))

# Each supply-bypass capacitor belongs to ONE op-amp's supply pin and has to
# sit next to it: the whole job of a 100 nF bypass is to supply transient
# current through as little loop inductance as possible, and a centimetre of
# trace is already ~10 nH.  Nothing else in the cost function can see this -
# a bypass cap's two nets (+15V/-15V and GND) span the board anyway, so its
# wirelength barely changes wherever it goes - and the search duly scattered
# all four of them 37-63 mm from the pins they are supposed to be
# decoupling, which is no decoupling at all.  The hand-placed through-hole
# board gets them to 11 mm by eye; 40 units is 10.2 mm, pin to pin.
# ON.  This was off for one round, because with it on nothing routed across
# 208 seed/route-order combinations - not because the constraint was wrong
# but because each attempt cost ~30 s and 208 of them was as far as the
# budget went.  Compiling the placement anneal took a trial to ~2.5 s, and
# the very next search found a clean board in 80 trials (SEED=11), which is
# a fair summary of what the performance work was actually for.
BYPASS_NEAR = [("C5", "U1", "+15V", 40.0), ("C6", "U1", "-15V", 40.0),
               ("C7", "U2", "+15V", 40.0), ("C8", "U2", "-15V", 40.0),
               ("C9", "U3", "+15V", 40.0), ("C10", "U3", "-15V", 40.0)]

# The mute shunts belong on their own buffer's input pin, for the same
# reason the bypass caps belong on their own supply pin: the constraint is
# local and physical, and nothing else in the cost model can see it.  A
# JFET's drain is the node it mutes, so left free the search will happily
# put it across the board, where the shunt picks up everything the trace
# runs past and the gate line has to be dragged back to the panel header.
# The mute chain is a SUBSYSTEM, and it has to be placed as one.  Pinning
# only the JFETs left the rest of it scattered, and the panel header then
# pulled SIX nets across the board on its own - three gate lines and three
# LED lines - which is the long-haul problem that *_PRE already causes,
# multiplied by six.  0 clean boards in 24 seeds, best 6 problems.
#
# So each band's gate parts sit on its own JFET, the header sits with them,
# and the LED resistors sit on the header.  Nothing here is a routing
# convenience: a gate pulldown belongs next to the gate it holds down, and
# the soft-start RC belongs next to the diodes it feeds.
# How close each JFET has to sit to the buffer input it shunts.  An env
# knob because it is the one number in this block that is a JUDGEMENT
# rather than a physical requirement: at audio frequencies 10 mm and
# 18 mm of shunt lead are equally irrelevant electrically, and the
# distance is really buying "the gate line does not cross the board",
# which the panel-row buttons now decide anyway.
MUTE_Q_NEAR = float(os.environ.get("MUTE_Q_NEAR", 40))
MUTE_NEAR = ([("Q%d" % (k + 1), "U3", "%s_MUTE" % nm, MUTE_Q_NEAR)
              for k, nm in enumerate(("HIGH", "MID", "LOW"))]
             + [("D%d" % (k + 1), "Q%d" % (k + 1), "MG%d" % (k + 1), 30.0)
                for k in range(3)]
             + [("R%d" % (34 + k), "Q%d" % (k + 1), "MG%d" % (k + 1), 30.0)
                for k in range(3)]
             # The LED feed resistor belongs beside its own BUTTON, not
             # beside the header.  Putting the buttons in the panel row
             # turned LX1-LX3 into board-spanning two-pad nets - the
             # *_PRE failure mode again, three more times - because R37
             # was anchored to J6 and J6 to the JFETs, so every LED feed
             # crossed the board and came back.  Anchoring the resistor to
             # the switch and the header to the middle switch leaves only
             # MG1-MG3 long, which is unavoidable: the JFET has to sit on
             # the buffer input it shunts and the button has to be on the
             # panel.
             + [("R%d" % (37 + k), "SW%d" % (k + 1), "LX%d" % (k + 1), 40.0)
                for k in range(3) if ("R%d" % (37 + k)) in VALUE]
             + ([("J6", "SW2", "LD2", 60.0)] if "J6" in VALUE else [])
             + [
                ("R40", "D2", "MUTE_SS", 60.0),
                ("C16", "D2", "MUTE_SS", 60.0),
                ("D4", "R40", "MUTE_SS", 40.0)])

# The input network is the one place on this board where a long trace is
# an AUDIO problem rather than a routing one, and nothing in the cost model
# can see it.  `N160_280` - the input buffer's non-inverting pin - sits at
# 47 kOhm to ground, the highest impedance in the signal path, and it is
# ahead of every bit of gain in the box, so anything it picks up arrives
# amplified.  `INPUT` is the master volume's wiper, up to 12.5 kOhm of
# source impedance, and equally unshielded.
#
# Left free, the search spread them: measured on the board this replaces,
# `N160_280` spanned 49 mm and `INPUT` 73 mm, with `R1` in the opposite
# corner from the op-amp it biases.  Both route perfectly well and no
# geometric check has anything to say about them - which is exactly why
# they need a constraint rather than a checker.  Same mechanism as the
# bypass caps, for the same reason: the requirement is local, physical,
# and invisible to wirelength alone.
INPUT_NEAR = [("R1", "U1", "N160_280", 25.0),
              ("C0", "U1", "N160_280", 30.0),
              ("C0", "VR6", "INPUT", 45.0)]

PLACER = place.Placer(_parts, seed=SEED, track_pitch=MAX_W + CLEAR,
                      near=BYPASS_NEAR + MUTE_NEAR + INPUT_NEAR,
                      plane_nets=PLANE_NETS)

# The panel row: fixed pitch, fixed order, all on one line.
# The two edge rows go down FIRST, before anything is seeded.  seed()
# skips grouped parts, so everything else spirals out around them rather
# than the rows having to fight their way into a board already full.
for _ref in PANEL:
    PLACER.set_pose(PLACER.idx[_ref], PANEL_X[_ref], PANEL_Y[_ref], 0)
for _ref in REAR:
    PLACER.set_pose(PLACER.idx[_ref], REAR_X[_ref], REAR_Y[_ref], 0)

# Weights are in cost-units per unit of whatever they measure, so what
# matters is their ratios.  Calibrated so that one fully starved pin-escape
# side (a SOIC face with seven pins and nothing but a neighbour's courtyard
# in front of them - worth ~92 before weighting) costs about as much as 60
# units of extra board height.  That is the trade this project kept getting
# wrong by hand in the other direction: it would take the shorter board and
# then spend days discovering the nets no longer route.
WEIGHTS = dict(
    ov=60.0,         # ramped hard by the anneal - see place.anneal()
    esc=40.0,        # pin-escape starvation: the failure this board keeps hitting
    # A plane pad with no room for a via.  `the ground pour does not reach
    # N pad(s)` is the complaint that rejected almost every candidate this
    # project ever searched, always at an op-amp ground pin or a bypass
    # cap's, and the escape term above cannot express it: it is capped on
    # pad COUNT, so a SOIC face scores the same whether the gap in front of
    # it is three units or nine, and three fits no via.
    #
    # Priced above escape because escape has a fallback - a pin with a
    # cramped corridor may still route the long way round - and this does
    # not.  A fully sealed pad costs about 19 units of board height.
    #
    # Honest caveat: this does NOT change the PRE-ROUTING pour verdict.
    # Screening 40 seeds passes 40 with the term on and 40 with
    # PLANE_GAP=0, because plane_stubs() running before the signal nets
    # already vias its way out of those pockets.  What it buys is room for
    # the pour to SURVIVE routing, and that is measured but noisy: over six
    # seeds, 60 DRC problems against 75, four seeds better and two worse.
    # A better average placement, not a guarantee for any one seed.  See
    # docs/pcb-notes-smd.md.
    pesc=60.0,
    cong=5.0,        # RUDY overflow
    hpwl=0.15,       # wirelength, as a proxy for everything not modelled
    # The size pressure is an env knob because it is the one weight worth
    # re-tuning: the others price routability, which now gets CHECKED by
    # actually routing, so this is the only one still trading against a
    # thing the search cannot see for itself.
    # 400, not 60.  The panel row fixes the width at six controls x
    # PANEL_PITCH whatever else happens, and `w` below only charges for
    # width PAST that floor - so the width up to it is free and height is
    # the only thing left to trade against.  At 60 the anneal did not
    # spend that free width: the right-hand fifth of the board carried 10
    # of 222 pads while the middle ran at 1.7x the average density, and the
    # board was correspondingly tall.
    #
    # The reason is structural rather than a bad weight: height is a
    # BOUNDING BOX, so only the topmost and bottommost parts get any credit
    # for moving, while every other part sees pure wirelength cost for
    # spreading sideways.  Raising the price of height is what makes that
    # trade worth taking for the parts in between.
    #
    # Measured, four seeds routed at each setting: 60/150/300/400 is not
    # monotonic - 150 is worse than either side on both axes - but 400
    # produced the first board this project has verified CLEAN since the
    # plane-escape term went in, at 114.3 x 77.5 mm against 114.3 x 102.9
    # for the board it replaced.  A quarter less board.
    h=float(os.environ.get("W_H", 400)),
    w=120.0,         # width past the panel floor is pure waste - push hard
    wfloor=PANEL_SPAN,
    # Nothing outside the panel row or the rear row.  This is not a
    # routability surrogate like the others - it is a MECHANICAL
    # constraint, because a part in front of the pot row is a part the
    # front panel has to close on - so it is priced to be unpayable
    # rather than to be traded.  At 40 it was traded: the anneal parked
    # J6 5.7 mm in front of the panel row and paid 20k out of a 142k
    # total to keep it near its switch.
    edge=float(os.environ.get("W_EDGE", 400)),
    near=25.0,       # bypass caps must reach their own op-amp's supply pin
    t0=150.0, t1=0.5,
)
# 25000, and like RESTARTS this is not a "more is better" knob.  The
# anneal optimises a SURROGATE for routability; past a point, optimising it
# harder just fits the surrogate more closely, and the surrogate and the
# router disagree.  Measured: 90000 moves produced boards the cost function
# liked and the router did not (0 of 28 seeds verified clean), where 25000
# leaves layouts that route.  Both times this has been checked - here and
# for RESTARTS - the more heavily optimised placement was the worse board.
MOVES = int(os.environ.get("MOVES", 25000))

PLACE_LOG = int(os.environ["PLACE_LOG"]) if "PLACE_LOG" in os.environ else None

# Placement is deterministic in its inputs, and route-order search re-runs
# the generator many times over the SAME placement with a different
# ROUTE_SEED - so without this, a sweep of 8 net orders paid for 8
# identical anneals (~25 s each) to route 8 times (~8 s each).  The cache
# key covers everything the placement depends on, including the probed
# footprint geometry, so editing a footprint or a weight invalidates it
# rather than silently reusing a stale layout.
PLACE_CACHE = os.path.join(ROOT, ".place-cache")


def _place_key():
    import hashlib
    h = hashlib.sha256()
    # The WHOLE probe result, not just the bounding box.  The placement
    # cost model reads pad positions (escape, plane escape, wirelength)
    # and the body rectangles (courtyard overlap), and neither is implied
    # by the box: swap two pads of a footprint, or move a pad row inside
    # a silk outline that already sets the extent, and the box is
    # unchanged while every term that consumes it moves.  That is the
    # same failure as hashing the weights but not the cost function -
    # already in this file's history once - one level further down.
    h.update(repr([(r, sorted((rot, g["box"], g["body"], g["pads"])
                              for rot, g in sorted(gg.items())))
                   for r, gg in sorted(GEOM.items())]).encode())
    h.update(repr(sorted(netdoc["nets"].items())).encode())
    h.update(repr(sorted((k, v) for k, v in WEIGHTS.items())).encode())
    # The cost MODEL, not just its weights.  A cached pose is only valid
    # for the function that produced it, and editing that function is
    # exactly when a stale one does the most damage: the RUDY box-clamp fix
    # changed every placement on the board, and the next run happily
    # reported "reusing the cached layout" and re-routed the old one.  Both
    # placers are hashed because either can be the one in use.
    # gen_pcb_smd.py is in here too, and it is not paranoia.  A parallel
    # batch reported SEED=15 as a 194.6 x 66.5 mm board with 5 DRC
    # problems; re-run alone with the cache cleared, the identical trial
    # gives 145.3 x 62.2 mm and 2.  Six cold-cache runs in a row are
    # byte-identical, so the placer is deterministic and the cache had
    # served a pose computed by code that no longer existed.  GEOM covers
    # footprint geometry, but everything else this file decides before the
    # anneal runs - the pinned rows, the edge margins, the mounting-hole
    # keepouts, which parts are grouped - was outside the key.
    #
    # It costs a re-placement whenever this file is edited.  That is a few
    # seconds; the alternative is routing a layout from a different
    # codebase and believing the number.
    for _src in ("place.py", "anneal.c", "canneal.py", "gen_pcb_smd.py"):
        try:
            with open(os.path.join(HERE, _src), "rb") as _f:
                h.update(_f.read())
        except OSError:
            pass
    # BYPASS_NEAR belongs in the key: it changes the placement, so without
    # it here, switching the constraint on silently reuses a layout
    # computed without it.
    h.update(repr(place.PLANE_GAP).encode())
    # WHICH angles the anneal may propose, and which are left for the
    # polish pass.  Not implied by anything above: FLIP_ROT=1 and
    # FLIP_ROT=2 probe the SAME four angles per two-pad part, so GEOM is
    # byte-identical between them while the two produce different layouts.
    # Hashing the probe result but not the split is precisely the cache bug
    # this file has already shipped once.
    h.update(repr((sorted((k, tuple(v)) for k, v in ROTS.items()),
                   sorted((k, tuple(v)) for k, v in FLIP_ROTS.items()))
                  ).encode())
    # And WHICH polish runs over those angles.  Same trap one level along:
    # POLISH=flip and POLISH=all read the identical ROTS/FLIP_ROTS split
    # and the identical place.py, and produce different final poses - the
    # A/B measured 6 moves against 21 on the same seed.  Without this, the
    # second arm of that A/B would have been served the first arm's answer
    # for any seed the first arm had already run.
    h.update(os.environ.get("POLISH", "flip").encode())
    h.update(repr((MOVES, RESTARTS, PANEL_PITCH, SWITCH_PITCH,
                   sorted(PANEL_X.items()), sorted(PANEL_Y.items()),
                   sorted(REAR_X.items()), sorted(REAR_Y.items()), EDGE,
                   MOUNT_INSET, MOUNT_KEEP, SEED,
                   os.environ.get("ESC_CAP"), os.environ.get("ESC_FLOOR"),
                   os.environ.get("SUPPLY"), BYPASS_NEAR, MUTE_NEAR,
                   sorted(PLANE_NETS),
                   os.environ.get("PLACER"))).encode())
    # The pinned poses replace the anneal, and the learned route order is
    # filed under this key too.
    h.update(repr(sorted((_PIN or {}).items())).encode())
    return h.hexdigest()[:32]


def _cached_pose():
    if os.environ.get("NO_PLACE_CACHE"):
        return None
    f = os.path.join(PLACE_CACHE, _place_key() + ".json")
    if not os.path.exists(f):
        return None
    try:
        d = json.load(open(f))
    except ValueError:
        return None
    pose = {k: tuple(v) for k, v in d["pose"].items()}
    # A cached pose is only usable if it places EXACTLY this board's parts.
    # The key is meant to guarantee that and this is belt-and-braces, but
    # the belt has failed: a parallel batch reported SEED=15 as a
    # 194.6 x 66.5 mm board with 5 DRC problems, and the identical trial
    # re-run with this directory cleared gave 145.3 x 62.2 mm and 2.  The
    # mechanism was never pinned down - a build race was hypothesised and
    # disproved by direct test - so the response is a check that does not
    # depend on knowing it.  A pose that is missing a part silently draws a
    # smaller board; a pose carrying one that no longer exists draws a
    # phantom.  Either way the run reports a board nobody can reproduce.
    if set(pose) != set(ROTS):
        _missing = sorted(set(ROTS) - set(pose))[:4]
        _extra = sorted(set(pose) - set(ROTS))[:4]
        print("  placement: ignoring a cached layout for a different part "
              "set (missing %s, unknown %s)" % (_missing or "-", _extra or "-"),
              flush=True)
        return None
    return (pose, d["before"], d["after"])


def _save_pose(pose, before, after):
    if os.environ.get("NO_PLACE_CACHE"):
        return
    try:
        os.makedirs(PLACE_CACHE, exist_ok=True)
        json.dump(dict(pose={k: list(v) for k, v in pose.items()},
                       before=before, after=after),
                  open(os.path.join(PLACE_CACHE, _place_key() + ".json"), "w"))
    except OSError:
        pass
# 2, and this is NOT a "more is better" knob.  The restart loop keeps the
# lowest-COST placement, and cost is a surrogate for routability, not a
# measurement of it: raising this to 4 found a placement the surrogate
# scored better and the router did visibly worse on (7 DRC problems where
# best-of-2 had none).  Picking a board is done by routing candidates -
# see tools/find_board.py - not by making this number bigger.
RESTARTS = int(os.environ.get("RESTARTS", 2))


def run_placement(rng_seed):
    """One full placement attempt.

    Pass 1 sizes the board without knowing where the mounting holes will
    be - they are at the corners of an outline that does not exist yet.
    Pass 2 reserves those corners and re-runs from the pass-1 answer.  Two
    cheap passes rather than one, because the alternative (a keepout
    anchored to a board whose size is still moving) makes every incremental
    cost in the search subtly wrong."""
    PLACER.rng.seed(rng_seed)
    PLACER.fixed_boxes = []
    for _ref in PANEL:
        PLACER.set_pose(PLACER.idx[_ref], PANEL_X[_ref], PANEL_Y[_ref], 0)
    for _ref in REAR:
        PLACER.set_pose(PLACER.idx[_ref], REAR_X[_ref], REAR_Y[_ref], 0)
    PLACER.seed()
    PLACER.anneal(moves=MOVES // 3, w=WEIGHTS, report=PLACE_LOG)
    x0, y0, x1, y1 = PLACER.extent()
    # Where the holes will actually be.  In X they sit OUTSIDE the parts by
    # construction - the board is widened to make room for them - so the
    # reserved box is centred `CLEAR + MOUNT_R` beyond each end of the
    # layout, not inset from a corner.  It used to be inset by
    # `MOUNT_INSET - EDGE` = 9 units INSIDE the part extent, which reserved
    # four corner regions for holes that are no longer there and pushed
    # parts away from a phantom obstacle.  In Y they are still inset,
    # because the two pinned rows run the full width and the holes have to
    # live among them.
    _mx = CLEAR + MOUNT_R
    PLACER.fixed_boxes = [
        (cx - MOUNT_KEEP, cy - MOUNT_KEEP, cx + MOUNT_KEEP, cy + MOUNT_KEEP)
        for cx in (x0 - _mx, x1 + _mx)
        for cy in (y0 - EDGE + MOUNT_INSET, y1 + EDGE - MOUNT_INSET)]
    return PLACER.anneal(moves=MOVES, w=WEIGHTS, report=PLACE_LOG)


PLACER.seed()
PLACER.full_cost(WEIGHTS)
BEFORE = float(PLACER.net_hpwl.sum())


def _pinned_pose():
    """The committed placement, read from tools/placement.json.

    The anneal is chaotic: renaming the two ends of a pot moved every part
    on the board and turned a clean layout into one with an unrouted net,
    and 59 fresh seeds found nothing as good.  A correction to the circuit
    should not cost the layout, so the poses are an INPUT now and a bare run
    only routes.  Naming a SEED asks for a new placement, which is what
    find_board.py does; to keep one it finds, write its poses here."""
    if "SEED" in os.environ or not os.path.exists(PINNED):
        return None
    pose = {k: tuple(v) for k, v in json.load(open(PINNED))["pose"].items()}
    if set(pose) != set(ROTS):
        raise SystemExit("tools/placement.json does not place this board's "
                         "parts: %s" % sorted(set(pose) ^ set(ROTS)))
    return pose


PINNED = os.environ.get("PLACEMENT", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "placement.json"))
_PIN = _pinned_pose()
_HIT = (_PIN, 0.0, 0.0) if _PIN else _cached_pose()

# The anneal lands in a different local minimum from each start, and the
# spread between them is worth more than the same time spent on a longer
# single run.  Restarts are seconds; routing is minutes - so it is much
# cheaper to search placement properly and route once than to route a
# mediocre placement and go looking for a board size that rescues it.
_best = (float("inf"), None, None)
for _try in range(0 if _HIT else RESTARTS):
    _cost = run_placement(SEED + 1000 * _try)
    _x0, _y0, _x1, _y1 = PLACER.extent()
    print("  placement %d/%d: cost %.0f, %.1f x %.1f mm"
          % (_try + 1, RESTARTS, _cost, (_x1 - _x0 + 2 * EDGE) * 0.254,
             (_y1 - _y0 + 2 * EDGE) * 0.254), flush=True)
    # Which term the cost is actually made of.  The anneal's own report
    # line prints six of the eight and, being inside _anneal_py, prints
    # nothing at all when the compiled placer is in use - which is always.
    # A total is not a diagnosis: this board's cost went from ~2e4 to ~5e7
    # when nine parts were added, and no amount of staring at the total
    # says which term did it.
    _t = PLACER.terms(WEIGHTS, PLACER.total_overlap())
    print("    " + "  ".join("%s %.0f" % (k, v)
                             for k, v in sorted(_t.items(), key=lambda kv: -kv[1])),
          flush=True)
    if _cost < _best[0]:
        _best = (_cost, PLACER.snapshot(), float(PLACER.net_hpwl.sum()))
if _HIT:
    POSE, BEFORE, AFTER = _HIT
    print("  placement: %s" % ("pinned by tools/placement.json" if _PIN else
                               "reusing the cached layout for these inputs"))
else:
    PLACER.restore(_best[1])
    PLACER.full_cost(WEIGHTS)
    # Last, and only on the placement that won: turning a two-pin part end
    # for end costs the anneal nothing it can see (about 18 cost units on
    # a total near 5e5) and costs the ROUTER a trace that has to cross the
    # part to reach the neighbour on its other side.  See place.flip_pass().
    _turned = PLACER.flip_pass(WEIGHTS)
    if _turned:
        _hp = float(PLACER.net_hpwl.sum())
        print("  placement: re-angled %d part(s), "
              "half-perimeter %.0f -> %.0f mm"
              % (_turned, _best[2] * 0.254, _hp * 0.254), flush=True)
        _best = (_best[0], _best[1], _hp)
    AFTER = _best[2]
    POSE = PLACER.result()
    _save_pose(POSE, BEFORE, AFTER)
# The left and right margins are wider than the front and rear ones, and
# for a mechanical reason rather than an electrical one: a mounting hole
# has to sit OUTBOARD of every component, so that the board is supported
# beyond the parts rather than under them.  Before this, the corner holes
# walked inward to clear the panel row and left `VR6` cantilevered 10.7 mm
# past the bottom-left screw - the master volume knob hanging off an
# unsupported corner, which is where a knob gets leaned on.
#
# Width needed beyond the outermost part, working outwards:
#     CLEAR              hole keepout to the part
#     2 * MOUNT_R        across the hole
#     MOUNT_EDGE_MIN     board material outside it
# Everything left and right of the parts is therefore empty by
# construction, so the holes cannot collide with anything and the "walk"
# below only ever has to move them in Y.
_bx1 = max(POSE[r][0] + GEOM[r][POSE[r][2]]["box"][2] for r in POSE)
_by1 = max(POSE[r][1] + GEOM[r][POSE[r][2]]["box"][3] for r in POSE)

# THE BOARD SIZE, at last: whatever the arrangement turned out to need, plus
# an edge margin, rounded up to a whole unit so the outline lands on the
# routing grid.
# 1.2 mm of FR4 outside each hole, against validate_fab.py's 1.0 mm floor.
# A generator that aims exactly at the checker's limit trips it on
# rounding - this one did, reporting "1.00 mm, under the 1.00 mm minimum" -
# and more to the point a limit is not a target.  Same reason CLEAR is
# 8 mil against JLCPCB's 5.
MOUNT_EDGE_MIN = 1.20 / 0.254
EDGE_X = max(EDGE, CLEAR + 2 * MOUNT_R + MOUNT_EDGE_MIN)
BW = math.ceil(_bx1 + 2 * EDGE_X)
BH = math.ceil(_by1 + 2 * EDGE)
# ---- commit the placement: draw every part where the search put it -------
PLACED_BOX = {}          # ref -> courtyard box in board coordinates
for _ref in sorted(POSE):
    _x, _y, _rot = POSE[_ref]
    xf_push(_x + EDGE_X, _y + EDGE, _rot)
    try:
        drawer(_ref)()
    finally:
        xf_pop()
    _b = GEOM[_ref][_rot]["box"]
    placed.append((_x + EDGE_X + _b[0], _y + EDGE + _b[1],
                   _x + EDGE_X + _b[2], _y + EDGE + _b[3]))
    PLACED_BOX[_ref] = placed[-1]


# ---- artwork --------------------------------------------------------------
# Printing that belongs to the board rather than to a part.  It goes down
# before routing, so the text keepouts below apply to it like any other
# label.  Positions are in part-area coordinates, like placement.json, and
# match the rows in tools/arrange_board.py.
MASKOPEN = 7                 # EasyEDA's top solder mask layer
GOLD_W = 2.2                 # bare-copper line, 0.56 mm
ART_KEEP = []                # rectangles no top-layer signal may enter
GOLD = []                    # the bare-copper lines themselves


def art_line(pts, w=SILK_W):
    track([(x + EDGE_X, y + EDGE) for x, y in pts], TOPSILK, w)


def cut_box(x0, y0, x1, y1, c=4.0):
    """A closed outline with its corners cut at 45 degrees, like the traces."""
    return [(x0 + c, y0), (x1 - c, y0), (x1, y0 + c), (x1, y1 - c),
            (x1 - c, y1), (x0 + c, y1), (x0, y1 - c), (x0, y0 + c),
            (x0 + c, y0)]


def art_heading(x, y, text, width, onward=False):
    """A stage name with a bar over it that starts with a solid tab, and
    arrows after it where the signal carries on to the next stage."""
    for k in range(3 if onward else 0):
        at = x + width + 3 + 3.5 * k
        art_line([(at, y - 10.5), (at + 2.5, y - 8), (at, y - 5.5)])
    art_line([(x, y - 8), (x + width, y - 8)])
    art_line([(x, y - 8), (x + 9, y - 8)], 2.0)
    silk(x + EDGE_X, y + EDGE, text, 5.0)


def art_response(x0, y0, x1, y1):
    """This board's own three responses, in bare gold-plated copper.

    Drawn from the formula and not freehand: 12 dB/octave Linkwitz-Riley,
    with both knobs at the end of their travel that sets the bands widest
    apart.  20 Hz - 20 kHz across, 0 to -30 dB down."""
    lo = float(RANGES["VR2"].split("Hz")[0])
    hi = 1000.0 * float(RANGES["VR1"].split("-")[1].replace("kHz", ""))

    def lp(f, f0):
        return 1.0 / (1.0 + (f / f0) ** 2)

    def hp(f, f0):
        return 1.0 - lp(f, f0)

    n = 90
    for shape in (lambda f: lp(f, lo) * lp(f, hi),
                  lambda f: hp(f, lo) * lp(f, hi),
                  lambda f: hp(f, hi)):
        pts = []
        for k in range(n + 1):
            db = 20 * math.log10(max(shape(20 * 1000 ** (k / n)), 1e-9))
            if db >= -30.0:
                pts.append((x0 + (x1 - x0) * k / n + EDGE_X,
                            y0 - (y1 - y0) * db / 30.0 + EDGE))
        GOLD.append(pts)
        track(pts, MASKOPEN, GOLD_W)
    art_line([(x0, y0 - 5), (x0, y1 + 3), (x1, y1 + 3)])
    for f, text in ((20, "20"), (200, "200"), (2000, "2k"), (20000, "20k")):
        x = x0 + (x1 - x0) * math.log10(f / 20.0) / 3
        art_line([(x, y1 + 3), (x, y1 + 5.5)])
        silk(x + EDGE_X - 0.31 * 3.6 * len(text), y1 + 10.5 + EDGE, text, 3.6)
    for at, text in ((0.06, "LOW"), (0.385, "MID"), (0.86, "HIGH")):
        silk(x0 + (x1 - x0) * at + EDGE_X, y0 - 5 + EDGE, text, 5.0)
    ART_KEEP.append((x0 + EDGE_X - 2, y0 + EDGE - 3, x1 + EDGE_X + 2,
                     y1 + EDGE + 2))


ART_FROM = len(shapes)
if _PIN and "VR1" in RANGES:
    art_response(72.0, 14.0, 180.0, 56.0)
    for _jack in ("J5", "J4", "J3"):
        _x = POSE[_jack][0]
        art_line(cut_box(_x - 34.5, 43.6, _x + 36.5, 73.0))
    art_line(cut_box(468.0, 43.6, 548.0, 73.0))
    art_heading(72.0, 86.6, "HIGH/MID FILTER", 46.0, True)
    art_heading(212.0, 86.6, "MID/LOW FILTER", 46.0, True)
    art_heading(1.15, 148.0, "INPUT", 34.0, True)
    art_heading(352.0, 86.6, "OUTPUTS", 40.0)
    art_heading(462.0, 124.0, "MUTES", 40.0)
ART_TO = len(shapes)


# ---- mounting holes: a corner is a WISH, not a position ------------------
# The four holes used to be pinned at a fixed inset from each corner, which
# works only for as long as nothing else wants that corner.  Something
# does: the rear row's outermost terminal blocks sit at the panel row's
# outermost x, hard against the same corners, and they are PINNED - they
# cannot move out of the way.  Raising the inset far enough to leave
# sensible board material around an M3 hole drove the hole straight into
# J3.2 or J2.1 on every seed tried, which reads as a routing failure and is
# not one.
#
# So the position is an OUTPUT, like the board size.  Each hole starts at
# its nominal corner inset and, if that collides, walks in along the
# diagonal until it clears every pad and every courtyard.  The board-edge
# material rule is a floor a candidate may never break: moving a hole
# further in is always allowed, moving it back out is not.
#
# Same shape of fix as pad_plane_via() - offer a ladder of real positions,
# test each against exact geometry, take the first that passes, and fail
# loudly rather than shipping one that does not.
# How far from its nominal corner a hole may be pushed.  60 units is
# 15 mm, which is a long way for a "corner" hole and still much better than
# the alternative: this is a hard failure, so too small a window turns a
# usable placement into no board at all.  At 40 it did exactly that to the
# reference Python placer's layout.  The committed board finds its four
# holes within 37 units, so widening the window changes nothing about it -
# checked, byte-identical.
MOUNT_WALK_MAX = 60.0


def _hole_clear(hx, hy):
    """Does a mounting hole at (hx, hy) clear every pad and courtyard?"""
    if min(hx, BW - hx, hy, BH - hy) - MOUNT_R < MOUNT_EDGE_MIN:
        return False
    for _p in pads:
        if (d_pt_rect(hx, hy, (_p["x"] - _p["w"] / 2, _p["y"] - _p["h"] / 2,
                               _p["x"] + _p["w"] / 2, _p["y"] + _p["h"] / 2))
                - MOUNT_R < CLEAR):
            return False
    for _b in placed:
        if d_pt_rect(hx, hy, _b) < MOUNT_R:
            return False
    return True


def _place_mount_hole(cx, cy):
    """Nominal corner (cx, cy); nearest clear position to it.

    Searching a REGION rather than walking a line, because the useful
    escape direction is not the diagonal.  A hole trapped by the rear row
    wants to move either along the edge, into the gap between two terminal
    blocks, or straight inward past the row - and the diagonal does
    neither, it slides along the row into the next terminal.  Candidates
    are ordered by distance from the nominal corner, so the hole moves as
    little as the geometry allows.
    """
    step = 1.0
    n = int(MOUNT_WALK_MAX / step)
    cands = sorted(((dx * dx + dy * dy, cx + dx * step, cy + dy * step)
                    for dx in range(-n, n + 1) for dy in range(-n, n + 1)),
                   key=lambda c: (c[0], c[1], c[2]))
    for d2, hx, hy in cands:
        if _hole_clear(hx, hy):
            return hx, hy, math.sqrt(d2) * step
    raise SystemExit(
        "no clear position for the mounting hole near (%.1f, %.1f) within "
        "%.0f units: nothing in that corner clears the pads and courtyards. "
        "That is a PLACEMENT problem, not a routing one - try another SEED."
        % (cx, cy, MOUNT_WALK_MAX))


# X is FIXED, as far out as the board-material rule allows, and only Y is
# allowed to move.  EDGE_X guarantees that strip is empty of components,
# so a hole there is clear of everything horizontally by construction -
# which is the point: every part is inboard of every screw.  Y still walks,
# because the front and rear rows run the full width and a hole has to find
# its way past them.
MOUNT_X = MOUNT_R + MOUNT_EDGE_MIN
MOUNT_HOLES, _MOUNT_WALK = [], []
for _cx in (MOUNT_X, BW - MOUNT_X):
    for _cy in (MOUNT_INSET, BH - MOUNT_INSET):
        _hx, _hy, _walk = _place_mount_hole(_cx, _cy)
        MOUNT_HOLES.append((_hx, _hy))
        _MOUNT_WALK.append(_walk)
if any(_MOUNT_WALK):
    REPORT.append("mounting holes moved %s units from the nominal corner to "
                  "clear the edge rows"
                  % ", ".join("%.1f" % _w for _w in _MOUNT_WALK))

# NO locating-boss holes are drilled.  They used to be, at a position that
# was openly a guess - no verified dual-gang drawing was ever found, and
# LCSC's footprint API (the one CLAUDE.md documents) now answers 403, so
# there is no way from here to turn the guess into a measurement.
#
# Between shipping an unverified hole and shipping none, none is strictly
# safer: a missing hole is two minutes with a drill against your own part's
# datasheet, and a hole in the wrong place is a re-order.  These pots are
# panel-mounted with the shaft through the front panel and a nut, so the
# panel carries the mechanical load and the bosses are an aid, not the
# fixing.
#
# It also removes, for free, the only thing the sweep-range silkscreen was
# colliding with.
#
# If the pots you buy DO have locating bosses, drill the two holes to match
# their datasheet before ordering the board - see docs/pcb-notes-smd.md.


# ==========================================================================
#  routing
# ==========================================================================
NX, NY = int(BW / GRID), int(BH / GRID)
# One contiguous (NLAY, NY, NX) block with per-layer VIEWS into it, rather
# than independent arrays.  The views alias the same memory, so
# occ[L][y, x] = v still works exactly as before, but the compiled router
# can be handed OCC directly instead of np.stack()-ing the layers on
# every single net - which at this grid size was copying ~10 MB per search.
#
# The GND plane layer is in this grid even though nothing routes on it:
# keeping ONE layer indexing for the router, the stamping and the pour is
# worth a few megabytes of array that stays empty.  croute is told which
# index it is and refuses to put a track there.
OCC = np.zeros((NLAY, NY, NX), dtype=np.int32)
occ = [OCC[i] for i in range(NLAY)]
# A cell can fall inside the keep-out of more than one net.  Recording only the
# first claimant would let the second net route there, so contested cells are
# flagged separately and are passable to nobody.
CONTESTED = np.zeros((NLAY, NY, NX), dtype=np.uint8)
contested = [CONTESTED[i] for i in range(NLAY)]
NETID = {n: i + 1 for i, n in enumerate(sorted(netdoc["nets"]))}
ROUTED = []          # (layer, [(x, y), ...], net) track polylines
VIAS = []            # (x, y, net)

# Dilation radii: a cell left unstamped guarantees that a track centreline
# placed there clears foreign copper.  GRID is added so that quantising a
# centreline onto the grid cannot eat into the clearance.
# No grid margin here: pad centres and the routing grid are both multiples of
# 0.5, so a centreline between two SOIC pads lands exactly on the midpoint.
# Keeping the margin would close every channel between adjacent SOIC pins.
# A pad's keepout has to anticipate the WIDEST trace that might later route
# past it - any pad could have a fat GND run go by - so it must be sized off
# MAX_W, not off the pad's own net.  (An earlier version of this line sized it
# off the pad's own net, which is backwards: the pad's own net tells you what
# connects TO the pad, not what might pass NEAR it.  That under-reserved every
# signal pad by exactly the signal/power half-width difference, and every
# resulting clearance violation in testing was that gap almost to the mil.)
#
# The one deliberate exception is the SOIC-14 pins themselves: at their 50 mil
# pitch, the gap between two adjacent pads is only wide enough for a signal
# trace to thread the midpoint - a 20 mil power trace could never physically
# fit there even ignoring clearance, so reserving MAX_W margin there would
# only block the signal escape route this session already fixed once, for no
# real safety benefit.  So IC pads keep the tight, own-width-based margin;
# everything else (terminals, passives, the pot) gets the full margin.
IC_REFS = set(U1S.values()) | set(U2S.values())


def pad_dilation(ref, net):
    """Every pad reserves for the WIDEST trace that might pass it, plus a
    grid margin.

    IC pads used to be a deliberate exception, reserving only for their own
    net's width and skipping the grid margin, to keep the channel between
    adjacent SOIC pins open.  Two things were wrong with that.  The channel
    is not actually open: SOIC pads are 2.5 units apart and a signal trace
    needs 2.8, so nothing legal ever fit there and the exception bought
    nothing.  And the exception applied to the pad's WHOLE perimeter, not
    just the inter-pin gap, so a trace running past an IC pin sat exactly
    on the clearance limit with nothing left for grid quantisation to eat -
    which is why every layout the placement search produced came back with
    the same 7.4-7.8 mil violations at U1A.1 and U2B.7 against an 8 mil
    rule.  The hand-tuned board never tripped it only because no trace
    happened to take that route.

    What eats the margin is the 45 degree chamfering: it moves a finished
    centreline off the grid nodes the router checked it on, and the
    analysis showing a chamfer stays inside the reserved margin assumed the
    FULL margin, which is the one thing IC pads did not have."""
    return CLEAR + MAX_W / 2


VIA_DIL = VIA_PAD / 2 + CLEAR + MAX_W / 2 + GRID
# a via is fatter than a track, so a cell that is safe for a track is not
# necessarily safe for a via - this is the extra margin one needs, sized off
# the thinnest trace since that is the smallest margin any occupied cell is
# guaranteed to already carry
VIA_EXTRA = VIA_PAD / 2 - SIG_W / 2 + GRID


def cells_in_rect(x0, y0, x1, y1):
    return (max(0, int(math.floor(x0 / GRID))), max(0, int(math.floor(y0 / GRID))),
            min(NX - 1, int(math.ceil(x1 / GRID))), min(NY - 1, int(math.ceil(y1 / GRID))))


def stamp_rect(layer, x0, y0, x1, y1, netid, dil):
    a, b, c, d = cells_in_rect(x0 - dil, y0 - dil, x1 + dil, y1 + dil)
    for L in grid_layers(layer):
        sub = occ[L][b:d + 1, a:c + 1]
        contested[L][b:d + 1, a:c + 1] |= (sub != 0) & (sub != netid)
        sub[sub == 0] = netid


# A disc stamped on a GRID-ALIGNED centre is the same array every time, so
# there are only ever a couple of distinct ones on a board - one per trace
# width, plus the mounting-hole and boss keepouts.  commit_path() stamps one
# per CELL of every finished trace, which came to ~94000 calls a run, each
# allocating two integer coordinate grids through np.mgrid purely to throw
# them away.  Building each radius once and translating it is exact: the
# offsets are identical, only the clip against the board edge differs.
_DISC_CACHE = {}


def _disc_mask(r):
    """The boolean disc of radius r, and its half-extent in cells."""
    hit = _DISC_CACHE.get(r)
    if hit is None:
        k = int(math.ceil(r / GRID))
        ys, xs = np.mgrid[-k:k + 1, -k:k + 1]
        hit = (k, ((xs * GRID) ** 2 + (ys * GRID) ** 2) <= r * r)
        _DISC_CACHE[r] = hit
    return hit


def stamp_disc(layer, x, y, r, netid):
    xi, yi = x / GRID, y / GRID
    if abs(xi - round(xi)) < 1e-9 and abs(yi - round(yi)) < 1e-9:
        k, disc = _disc_mask(r)
        cx, cy = int(round(xi)), int(round(yi))
        a, b, c, d = cx - k, cy - k, cx + k, cy + k
        ca, cb = max(0, a), max(0, b)
        cc, cd = min(NX - 1, c), min(NY - 1, d)
        if ca > cc or cb > cd:
            return
        m = disc[cb - b:cd - b + 1, ca - a:cc - a + 1]
        a, b, c, d = ca, cb, cc, cd
    else:
        a, b, c, d = cells_in_rect(x - r, y - r, x + r, y + r)
        # Use 1-D coordinate arrays and broadcasting to avoid allocating
        # a full meshgrid via `np.mgrid` every call (hot path).
        xs = (np.arange(a, c + 1) * GRID) - x
        ys = (np.arange(b, d + 1) * GRID) - y
        m = (ys[:, None] ** 2 + xs[None, :] ** 2) <= r * r
    for L in grid_layers(layer):
        sub = occ[L][b:d + 1, a:c + 1]
        csub = contested[L][b:d + 1, a:c + 1]
        csub |= m & (sub != 0) & (sub != netid)
        sub[m & (sub == 0)] = netid


HOLE_NET = 10 ** 6           # matches no net, so nothing can route through
for _hx, _hy in MOUNT_HOLES:
    stamp_disc(MULTI, _hx, _hy, MOUNT_R + CLEAR + MAX_W / 2 + GRID, HOLE_NET)
for _hx, _hy in POT_BOSSES:
    stamp_disc(MULTI, _hx, _hy, BOSS_R + CLEAR + MAX_W / 2 + GRID, HOLE_NET)

for p in pads:
    if p["net"]:
        stamp_rect(p["layer"], p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                   p["x"] + p["w"] / 2, p["y"] + p["h"] / 2,
                   NETID[p["net"]], pad_dilation(p["ref"], p["net"]))


# A pad's own literal footprint (shrunk slightly - the same shrink core_cells
# uses below) must stay reachable no matter what: this is what the silk
# keepout is never allowed to overwrite, only the keepout RING around a pad
# is fair game.  Nothing has been routed yet at this point in the program -
# only keepout reservations exist - so overwriting a ring is free of risk.
CORE_PROTECT = [np.zeros((NY, NX), dtype=bool) for _ in range(NLAY)]
for _p in pads:
    _a, _b2, _c, _d = cells_in_rect(_p["x"] - _p["w"] / 2 + 0.4, _p["y"] - _p["h"] / 2 + 0.4,
                                    _p["x"] + _p["w"] / 2 - 0.4, _p["y"] + _p["h"] / 2 - 0.4)
    for _L in grid_layers(_p["layer"]):
        CORE_PROTECT[_L][_b2:_d + 1, _a:_c + 1] = True




def stamp_rect_for_silk(layer, x0, y0, x1, y1, netid):
    """Claims every cell in the silk label's box except a pad's protected
    core.  Unlike stamp_rect, this deliberately overwrites (rather than
    contests) any pad keepout RING found there: a component's own future
    trace has no more right to route under its own label than a foreign one
    does, and forcing it out just makes it exit the pad in a slightly
    different direction."""
    a, b, c, d = cells_in_rect(x0, y0, x1, y1)
    for L in grid_layers(layer):
        sub = occ[L][b:d + 1, a:c + 1]
        protect = CORE_PROTECT[L][b:d + 1, a:c + 1]
        sub[~protect] = netid


# Keep top-layer copper out from under every silkscreen label, so "no silk
# over a trace" holds by construction instead of being fixed up label by
# label after the router disagrees with wherever the text landed.  Bottom
# copper is untouched - it's on the other side of the board, so it can't
# visually clash with top silk.
SILK_NET = 2 * 10 ** 6
for _b in ART_KEEP:
    stamp_rect_for_silk(TOP, _b[0], _b[1], _b[2], _b[3], SILK_NET)
for _sh in shapes:
    _b = text_bbox(_sh)
    if _b is not None:
        _sm = CLEAR + MAX_W / 2 + GRID
        stamp_rect_for_silk(TOP, _b[0] - _sm, _b[1] - _sm,
                            _b[2] + _sm, _b[3] + _sm, SILK_NET)


def core_cells(p):
    a, b, c, d = cells_in_rect(p["x"] - p["w"] / 2 + 0.4, p["y"] - p["h"] / 2 + 0.4,
                               p["x"] + p["w"] / 2 - 0.4, p["y"] + p["h"] / 2 - 0.4)
    layers = grid_layers(p["layer"])
    return {(L, xx, yy) for L in layers for yy in range(b, d + 1)
            for xx in range(a, c + 1)}


def via_ok(x, y, nid, extra=0.0):
    """A via needs more room than the track that leads to it.

    No relaxed mode, unlike passable(): a via is wider than a track and
    used by everything else that routes near it afterward, so the margin
    it needs is the real one, not the contested heuristic's - a relaxed
    via_ok is what let one retry through with an actual -5 mil (real
    overlap, not a false-positive margin flag) clearance violation before
    this was tightened back up. Trace cells can afford to be optimistic
    and let the geometric verifier be the final word; vias can't, because
    nothing downstream re-checks a via before treating the cells around it
    as claimed.

    Memoised (VIA_MEMO), cleared by anything that changes occupancy -
    astar() and commit_path() both.  It used to be cleared only by
    astar(), justified by "occ cannot change during a single search":
    true, and not enough, because the ground-stitching pass calls via_ok()
    DIRECTLY, outside any A* call, after every trace is committed, and read
    answers cached while those traces did not exist.  That put a GND
    stitching via 4.5 mil INSIDE an LP1 track - real overlap, caught only
    by the final geometric verifier, and only on some route orders.  This
    is the
    router's hottest path by a wide margin: it runs once per expanded
    node, does six numpy operations on an 11x11x2 window each time, and
    the same cell gets checked again from every neighbour that reaches it
    - up to four times over.  occ/contested cannot change during a single
    astar() call (stamping happens afterwards, in commit_path), so the
    cache is exactly equivalent to recomputing, not an approximation:
    unlike the expansion cap tried and reverted above, it cannot change
    which board sizes route."""
    # Include an occupancy/version token so cached answers are tied to the
    # board state that produced them.  `commit_path()` increments
    # `OCC_VERSION` whenever occupancy changes.
    key = (x, y, nid, extra, OCC_VERSION)
    hit = VIA_MEMO.get(key)
    if hit is not None:
        return hit
    if not hole_ok(x, y):
        VIA_MEMO[key] = False
        return False
    r = int(math.ceil((VIA_EXTRA + extra) / GRID))
    ok = True
    # Every ROUTABLE layer: a through-hole via lands on all of them.  The
    # ground plane is skipped, because its antipad is cut by the pour and
    # checking it would refuse every via on the board.
    for L in ROUTE_L:
        a, b = max(0, x - r), max(0, y - r)
        c, d = min(NX - 1, x + r), min(NY - 1, y + r)
        sub = occ[L][b:d + 1, a:c + 1]
        if np.any(((sub != 0) & (sub != nid)) |
                  contested[L][b:d + 1, a:c + 1]):
            ok = False
            break
    # Cap the memo size to avoid unbounded growth on long runs.
    if len(VIA_MEMO) > 200000:
        VIA_MEMO.clear()
    VIA_MEMO[key] = ok
    return ok


def dilate(mask, r_cells):
    """Box-dilate a boolean grid by r_cells in every direction.  A box is a
    safe superset of the disk we actually want, so this stays conservative.
    Shift-and-OR rather than a per-cell scan: vectorised passes over the
    whole grid, done ONCE per net, instead of a window check redone at every
    single cell A* visits - that per-cell version is what made the first
    attempt at this take minutes instead of seconds.

    SEPARABLE, which is exact and not an approximation: dilating by a box
    is the Minkowski sum with that box, and a box is the sum of a horizontal
    segment and a vertical one, so dilating along x and then along y gives
    the identical mask in 2*(2r+1) passes instead of (2r+1)^2.  At the
    values in use - r = 4 cells for POUR_CLEAR - that is 18 passes rather
    than 81, on a function pour_connectivity() calls four times and which
    itself runs about a dozen times per board.  Measured 5x faster on a
    1600x1400 grid, and checked bit-identical against the square version
    over random grids and every single-cell border position."""
    if r_cells <= 0:
        return mask
    h, w = mask.shape
    tmp = mask.copy()
    for dx in range(-r_cells, r_cells + 1):
        if dx == 0:
            continue
        xs = slice(max(0, dx), w + min(0, dx))
        xs_src = slice(max(0, -dx), w + min(0, -dx))
        tmp[:, xs] |= mask[:, xs_src]
    out = tmp.copy()
    for dy in range(-r_cells, r_cells + 1):
        if dy == 0:
            continue
        ys = slice(max(0, dy), h + min(0, dy))
        ys_src = slice(max(0, -dy), h + min(0, -dy))
        out[ys, :] |= tmp[ys_src, :]
    return out


def passable(L, x, y, nid, blocked_extra=None, relaxed=False):
    """blocked_extra (per layer, precomputed once per net - see main loop)
    widens the check beyond the literal cell.  Pad keepouts near the IC pins
    are deliberately tight (see pad_dilation) so a signal trace can still
    thread between two SOIC pins; a wide net routed nearby must check further
    out itself, since that tight reservation was not sized for it.

    relaxed drops the CONTESTED check: contested marks a still-*empty* cell
    where two different nets' conservative dilated margins merely overlapped,
    not where real copper sits - own_dil already bakes in CLEAR + MAX_W/2 +
    GRID of margin, so a contested cell often still has adequate real
    clearance. Used only for the second-pass retry on nets the strict pass
    couldn't reach; the independent geometric verifier checks exact distances
    on whatever it finds, so a relaxed path is never trusted blind."""
    # The bounds test is NOT redundant, and removing it is not safe.  The
    # neighbour loop pushes x+-1 from every cell it expands, so the frontier
    # only stays inside the board because this check refuses to ENTER the
    # border ring: reject x==0 and the search never reaches a cell that
    # could push x==-1.  Drop it and numpy does not complain - occ[L][y, -1]
    # silently reads the far edge of the board, so a trace can wrap from one
    # side to the other, while x==NX raises IndexError instead.
    if not (1 <= x < NX - 1 and 1 <= y < NY - 1):
        return False
    if not relaxed and contested[L][y, x]:
        return False
    v = occ[L][y, x]
    if not (v == 0 or v == nid):
        return False
    if blocked_extra is not None and blocked_extra[L][y, x]:
        return False
    return True


# A failed A* is far more expensive than a successful one: with no path to
# the target it drains the priority queue over the whole reachable grid -
# at GRID=0.25 on a ~400x200 board that is ~2.4M nodes across both layers -
# and it does it again on every relaxed retry round.
#
# This is a SAFETY VALVE, not a tuning knob: it must sit high enough that
# no route which would otherwise succeed ever hits it, or the router
# silently starts depending on it and results change with board size for
# no physical reason.  Both attempts at using it as a speed knob failed
# that test - 300k turned a config with ONE unroutable net into six, and
# even 1.2M (half the grid) still cost real routes.  Congested boards
# genuinely do explore most of the grid before finding a way through, so
# there is no cap that speeds up the hopeless case without also breaking
# the merely-difficult one.  Left effectively disabled: speed comes from
# the via_ok memo below and from running sweeps in parallel, neither of
# which changes a single routing decision.
MAX_EXPAND = int(os.environ.get("MAX_EXPAND", 10 ** 9))


# Where another DRILL may not go.  Hole-to-hole spacing is a property of
# the drill bit, not of the net: via_ok() is net-aware and will happily put
# a GND via on top of another GND via, which is perfectly good copper and
# impossible to manufacture.  A guard for exactly this already existed on
# the ground-stitching pass, and was never applied to the vias the ROUTER
# places - so once rip-up started producing 200+ vias a board, two GND
# vias landed with their drills overlapping by 0.305 mm.  Clean by every
# electrical check; rejected by validate_fab.
#
# A grid, not a scan over VIAS: via_ok() is the router's hottest call and
# an O(n) distance loop against a list that grows to a couple of hundred
# entries does not belong inside it.
HOLE_KEEP = np.zeros((NY, NX), dtype=bool)
HOLE_R = int(math.ceil((VIA_DRILL + MIN_HOLE_GAP) / GRID))


def stamp_hole(x, y):
    """Reserve the drill exclusion around a hole at board coords x, y."""
    cx, cy = int(round(x / GRID)), int(round(y / GRID))
    a, b = max(0, cx - HOLE_R), max(0, cy - HOLE_R)
    HOLE_KEEP[b:cy + HOLE_R + 1, a:cx + HOLE_R + 1] = True


def hole_ok(cx, cy):
    return not (0 <= cx < NX and 0 <= cy < NY and HOLE_KEEP[cy, cx])


VIA_MEMO = {}
OCC_VERSION = 0


def astar(sources, targets, nid, tgt_xy, extra=0.0, blocked_extra=None, relaxed=False):
    """Shortest DRC-legal path for one net, from any source cell to any
    target cell.

    Dispatches to the compiled kernel in router.c when it built, and to the
    Python implementation below otherwise (ROUTER=py forces the latter).

    The two apply the same legality rules - same neighbour set, same via
    rule, same 1.02x weighted heuristic - but they are not guaranteed to
    return the SAME path: that heuristic is deliberately inadmissible, so
    which of several equal-cost routes comes out first depends on
    tie-breaking, and the C version settles nodes with a closed set where
    the Python one re-pops them.  What is guaranteed is that any path
    either produces obeys the same clearance rules, and the independent
    geometric verifier re-checks whatever comes back regardless of which
    router found it.  Compare them on failing-net count, not path equality.

    This exists because routing was the whole program's bottleneck at
    minutes per run, which made it far too expensive to use as feedback -
    so placement quality got guessed at through hand-tuned proxy terms
    instead of measured.  Same board, same settings: ~20 minutes of
    Python A* becomes ~20 seconds."""
    if ROUTER != "py" and croute.available():
        return croute.route(
            OCC, CONTESTED,
            None if blocked_extra is None
            else np.ascontiguousarray(np.stack(blocked_extra), dtype=np.uint8),
            None, None, nid, relaxed,
            int(math.ceil((VIA_EXTRA + extra) / GRID)), 0.0, VIA_COST,
            sources, targets, tgt_xy, NY, NX, PLANE_L,
            LAYER_AXIS_ARR, LAYER_BIAS, DIAG_ROUTE)
    return astar_py(sources, targets, nid, tgt_xy, extra, blocked_extra, relaxed)


def astar_py(sources, targets, nid, tgt_xy, extra=0.0, blocked_extra=None,
             relaxed=False):
    # Safe because occ/contested are only mutated by commit_path, which
    # never runs while a search is in progress - see via_ok's note.
    # VIA_MEMO is NOT cleared here: its keys carry OCC_VERSION, and only
    # commit_path() changes occupancy, so answers cached by a previous
    # search over the same occupancy are still exactly correct.  Keep them;
    # the memo is the router's hottest single win.
    seen, prev = {}, {}
    h = []
    for s in sources:
        if passable(s[0], s[1], s[2], nid, blocked_extra, relaxed):
            key = s
            seen[key] = 0
            heappush(h, (0, key))
    tset = set(targets)
    expanded = 0
    while h:
        expanded += 1
        if expanded > MAX_EXPAND:
            return None
        f, cur = heappop(h)
        if cur in tset:
            path = [cur]
            while cur in prev:
                cur = prev[cur]
                path.append(cur)
            return path[::-1]
        L, x, y = cur
        g = seen[cur]
        # A via here is a through-hole one, so every other layer is one
        # via away rather than just the opposite one.  PLANE_L is skipped:
        # it is copper, but it is the solid ground plane and nothing
        # routes on it.
        nbrs = []
        _dirs = [(1, 0), (-1, 0), (0, 1), (0, -1)]
        if DIAG_ROUTE:
            _dirs += [(1, 1), (1, -1), (-1, 1), (-1, -1)]
        for _dx, _dy in _dirs:
            _c = 1.0 if not (_dx and _dy) else 1.41421356237309505
            if _dx and _dy and not (
                    passable(L, x + _dx, y, nid, blocked_extra, relaxed)
                    and passable(L, x, y + _dy, nid, blocked_extra, relaxed)):
                continue          # no corner-cutting through occupied cells
            if LAYER_AXIS[L] >= 0 and LAYER_BIAS > 1.0:
                _along = (_dx != 0) if LAYER_AXIS[L] == 0 else (_dy != 0)
                if not _along:
                    _c *= LAYER_BIAS
            nbrs.append((L, x + _dx, y + _dy, _c))
        nbrs += [(nl, x, y, VIA_COST) for nl in ROUTE_L if nl != L]
        for nl, nx_, ny_, c in nbrs:
            if not passable(nl, nx_, ny_, nid, blocked_extra, relaxed):
                continue
            if nl != L and not via_ok(x, y, nid, extra):
                continue
            ng = g + c
            k = (nl, nx_, ny_)
            if k in seen and seen[k] <= ng:
                continue
            seen[k] = ng
            prev[k] = cur
            # 1.02x on the heuristic (weighted A*, not strict A*): a plain
            # Manhattan heuristic on a mostly-open grid produces huge flat
            # frontiers of equal-f nodes, so the search explores an area
            # closer to O(distance^2) than O(distance) - it degrades toward
            # a blind flood fill exactly where a route has to cross open
            # board rather than hug existing copper.  This is the case that
            # made routing a wider, sparser board (to fit new front-panel
            # controls) take minutes instead of seconds. A 2% inflation
            # trades a usually-unmeasurable amount of extra trace length for
            # a search that actually commits to the goal direction; a valid,
            # DRC-clean route is all that matters here, not a truly shortest
            # one, and the independent post-route verifier checks the real
            # geometry regardless of how the path was found.
            heappush(h, (ng + 1.02 * (abs(nx_ - tgt_xy[0]) + abs(ny_ - tgt_xy[1])), k))
    return None


CHAMFER = 1.5   # 15 mil - 45-degree corner cut length.  Every point stamped
# while routing carries CLEAR + MAX_W/2 + GRID = 1.85 units of margin beyond
# its own half-width; a diagonal cut of length CHAMFER deviates from the
# original right-angle corner by at most CHAMFER/sqrt(2) = 1.06 units, well
# inside that margin, so cutting the corner can never intrude on a
# neighbouring net that routed later and treated the original stamped disc
# as occupied.


def chamfer(pts):
    """Replace each sharp interior 90-degree corner with a short 45-degree
    cut - standard PCB practice (avoids acid traps at etch, reads as
    intentional routing rather than a hand-drawn maze).  Endpoints, which
    land exactly on a pad or via, are left untouched."""
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        (px, py), (cx, cy), (nx_, ny_) = pts[i - 1], pts[i], pts[i + 1]
        d_in = math.hypot(cx - px, cy - py)
        d_out = math.hypot(nx_ - cx, ny_ - cy)
        c = min(CHAMFER, d_in / 2, d_out / 2)
        if c <= 1e-6:
            out.append((cx, cy))
            continue
        out.append((cx - (cx - px) / d_in * c, cy - (cy - py) / d_in * c))
        out.append((cx + (nx_ - cx) / d_out * c, cy + (ny_ - cy) / d_out * c))
    out.append(pts[-1])
    return out


def path_geometry(path):
    """Split a cell path into raw per-layer cell runs, via points, and
    chamfered polylines - no side effects.  Split out from emit_path so the
    relaxed retry pass can inspect a candidate path's real geometry and
    decide whether to commit it, instead of committing on faith."""
    runs, cur = [], [path[0]]
    via_pts = []
    for a, b in zip(path, path[1:]):
        if a[0] != b[0]:
            runs.append(cur)
            via_pts.append((a[1] * GRID, a[2] * GRID))
            cur = [b]
        else:
            cur.append(b)
    runs.append(cur)
    polys = []
    for run in runs:
        if len(run) < 2:
            continue
        pts = [(run[0][1] * GRID, run[0][2] * GRID)]
        for i in range(1, len(run) - 1):
            dx1, dy1 = run[i][1] - run[i - 1][1], run[i][2] - run[i - 1][2]
            dx2, dy2 = run[i + 1][1] - run[i][1], run[i + 1][2] - run[i][2]
            if (dx1, dy1) != (dx2, dy2):
                pts.append((run[i][1] * GRID, run[i][2] * GRID))
        pts.append((run[-1][1] * GRID, run[-1][2] * GRID))
        polys.append((GRID_LAYER[run[0][0]], chamfer(pts)))
    return runs, via_pts, polys


def drill_filter(net, via_pts):
    """The vias of a candidate path that actually need drilling, or None if
    one of them cannot be drilled.

    The C router picks its own layer changes and never calls via_ok(), so
    the drill-spacing rule cannot be enforced inside the search - it has to
    be enforced here, on the way in.  Two outcomes:

    * a via exactly on top of an existing one of the SAME net is dropped.
      The layers are already tied at that point, so the path is complete
      without it.  This is not a corner case: plane stubs stacked 11 vias
      on one cell, and the board came out with 203 vias at 152 distinct
      positions.
    * anything else that breaks the drill-to-drill minimum rejects the
      whole path, and the caller reroutes.  Dropping such a via instead
      would leave the path's two layers unjoined at that point."""
    out = []
    for vx, vy in via_pts:
        same = next((v for v in VIAS if v[0] == vx and v[1] == vy), None)
        if same is not None:
            if same[2] != net:
                return None          # someone else's hole, in the way
            continue                 # already tied here
        cx, cy = int(round(vx / GRID)), int(round(vy / GRID))
        if not hole_ok(cx, cy):
            return None
        if any(math.dist((vx, vy), (ox, oy)) < VIA_DRILL + MIN_HOLE_GAP
               for ox, oy in out):
            return None
        out.append((vx, vy))
    return out


def commit_path(net, nid, runs, via_pts, polys):
    """Stamp occupancy and record the geometry from path_geometry - the
    side-effecting half of what emit_path used to do in one step.

    Returns False without changing anything if a via cannot be drilled."""
    keep = drill_filter(net, via_pts)
    if keep is None:
        return False
    # Occupancy is about to change: increment the occupancy version so any
    # cached answers that include `OCC_VERSION` become stale, and clear the
    # VIA memo.  The GAP cache is NOT cleared here - it keys on feature
    # OBJECT IDENTITY (id()), and only build_features() replaces those
    # objects.
    #
    # There is no path-clear cache to invalidate: path_clearance_ok()
    # rebuilds its `others` list per call.  It is called once per accepted
    # net or stub - a few dozen times a board, against ~700 features - so
    # the rebuild is well under a millisecond and a cache would buy
    # nothing.  (An incremental-append branch used to sit here doing an
    # np.concatenate per commit, copying the whole growing array each
    # time; it was O(N^2) over a board and, by the end, dead code against
    # a cache nothing populated.)
    global OCC_VERSION
    OCC_VERSION += 1
    VIA_MEMO.clear()
    own_dil = net_width(net) / 2 + CLEAR + MAX_W / 2 + GRID
    for vx, vy in keep:
        VIAS.append((vx, vy, net))
        stamp_disc(MULTI, vx, vy, VIA_DIL, nid)
        stamp_hole(vx, vy)
    for run in runs:
        for c in run:
            stamp_disc(GRID_LAYER[c[0]], c[1] * GRID, c[2] * GRID, own_dil, nid)
    for layer, pts in polys:
        ROUTED.append((layer, pts, net))
    return True


def emit_path(path, net, nid):
    """Split a cell path into per-layer polylines, stamping as we go."""
    runs, via_pts, polys = path_geometry(path)
    return commit_path(net, nid, runs, via_pts, polys)


def path_clearance_ok(net, via_pts, polys):
    """Exact-geometry pre-commit check for the relaxed retry pass: would
    this candidate path actually violate clearance against any already
    placed copper of a different net?  Only relaxed mode needs this - the
    strict pass never routes through CONTESTED cells in the first place, so
    it can't produce a violation this check would catch; relaxed mode can
    and, once, did (a via at an actual -5 mil overlap, not a false-positive
    CONTESTED flag)."""
    cand = []
    for layer, pts in polys:
        hw = net_width(net) / 2
        for a, b in zip(pts, pts[1:]):
            cand.append(dict(k="seg", hw=hw, L={layer}, g=(a, b)))
    for vx, vy in via_pts:
        cand.append(dict(k="pt", hw=VIA_PAD / 2, L=set(ALL_COPPER), g=(vx, vy)))
    others = []
    for p in pads:
        if p["net"] and p["net"] != net:
            others.append(dict(k="rect", hw=0.0,
                               L=set(ALL_COPPER) if p["layer"] == MULTI else {p["layer"]},
                               g=(p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                                  p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)))
    for layer, pts, name in ROUTED:
        if name == net:
            continue
        hw = net_width(name) / 2
        for a, b in zip(pts, pts[1:]):
            others.append(dict(k="seg", hw=hw, L={layer}, g=(a, b)))
    for x, y, name in VIAS:
        if name == net:
            continue
        others.append(dict(k="pt", hw=VIA_PAD / 2, L=set(ALL_COPPER), g=(x, y)))
    # The pairs this must CONSIDER are cand x others - a few hundred
    # thousand on a routed board - but only a handful of them are anywhere
    # near each other, and exact segment-to-segment distance is far too
    # expensive to spend on the rest.  This is the same bounding-box
    # pre-filter verify() has used since it was the slow one, applied here
    # too: box-to-box distance is a lower bound on the real gap, so a pair
    # whose boxes are already CLEAR apart cannot violate CLEAR.  The
    # survivors still get the identical exact-geometry test, so the verdict
    # is unchanged - this is a lower bound, not an approximation.
    #
    # It matters more here than it does in verify(): plane_stubs() calls
    # this once per ground stub and the relaxed retry once per candidate
    # path, which made it the single most expensive function in a run -
    # more than the compiled router.
    if not cand or not others:
        return True
    if CGEOM:
        return not cgeom.cross_any(cand, others, CLEAR)
    ox0, oy0, ox1, oy1, olay = _expanded_boxes(others)
    for c in cand:
        gx0, gy0, gx1, gy1 = _feature_bbox(c)
        hw = c["hw"]
        cx0, cy0, cx1, cy1 = gx0 - hw, gy0 - hw, gx1 + hw, gy1 + hw
        clay = sum(1 << L for L in c["L"])
        dx = np.maximum(np.maximum(ox0 - cx1, cx0 - ox1), 0.0)
        dy = np.maximum(np.maximum(oy0 - cy1, cy0 - oy1), 0.0)
        near = np.nonzero((dx * dx + dy * dy <= CLEAR * CLEAR)
                          & (olay & clay != 0))[0]
        for j in near:
            if gap(c, others[j]) < CLEAR - 1e-9:
                return False
    return True


# Route order is the single most influential thing about this router, because
# it is single-pass with no rip-up: whichever net claims a corridor first
# keeps it.  The tiers below are the part that is reasoned about; WITHIN a
# tier the order was previously just whatever sorted() did, which is an
# arbitrary choice presented as if it were a decision.
#
# ROUTE_SEED makes that arbitrary part searchable instead.  It only permutes
# nets that the tiers rank equally, so it cannot undo the ordering that is
# actually justified, and ROUTE_SEED=0 reproduces the old behaviour exactly.
# Worth having because the measured clean rate over placements alone is only
# a couple of percent - the same layout often routes cleanly under one order
# and not another, and searching that is far cheaper than searching seeds.
# The route seed and net order that go with a pinned placement are pinned too.
_ROUTE_PIN = json.load(open(PINNED)) if _PIN else {}
_ROUTE_SEED = int(os.environ.get("ROUTE_SEED", _ROUTE_PIN.get("route_seed", 0)))
_ORDER_JITTER = {}
if _ROUTE_SEED:
    import random as _r
    _rng = _r.Random(_ROUTE_SEED)
    _ORDER_JITTER = {n: _rng.random() for n in netdoc["nets"]}


_SPAN_CACHE = {}


def _pad_span(name):
    """Bounding-box span of a net's pads, in units.  Placement-static:
    the pads do not move while the board is being routed, so cache the
    answer.  route_order() calls this once per net per pass and it used to
    rescan every pad of that net every time - O(pads²) in the worst case,
    for a value that is identical on every call after the first."""
    hit = _SPAN_CACHE.get(name)
    if hit is not None:
        return hit
    pts = [(p["x"], p["y"]) for p in pads if p["net"] == name]
    if len(pts) < 2:
        _SPAN_CACHE[name] = 0.0
        return 0.0
    v = max(max(p[0] for p in pts) - min(p[0] for p in pts),
            max(p[1] for p in pts) - min(p[1] for p in pts))
    _SPAN_CACHE[name] = v
    return v


# The widest-reaching signal nets on THIS board, measured.
#
# The count is a knob because it is a CONSTANT TUNED AGAINST A BOARD THAT
# HAS SINCE CHANGED SHAPE, which is a failure this repo has had before.
# Four was how many the old hardcoded list promoted - LP1 plus the three
# *_PRE nets - on a 49-footprint board with two front-panel controls, and
# promoting more was measured to be worse THERE.
#
# At 83 footprints and six controls the four widest are no longer those
# four.  On SEED=4 they are LOW, N1100_900, HIGH_VOL and N680_300, spanning
# 236/234/213/206 units, while INPUT_PRE (179), N530_700 (178) and the
# *_PRE nets sit just under the cut - and LOW_PRE and HIGH_PRE are exactly
# the nets that came back unrouted or split.  The span distribution is a
# smooth ramp with no gap at four.  ORDER_LOG=1 prints it.
#
# That observation is true and the obvious inference from it is FALSE, so
# it was measured: SEED=4 ROUTE_SEED=3 gives 1 unreached ground pad at
# N=4, 2 at N=8, and at N=12 that plus an unrouted MID_MUTE.  Promoting
# more is worse here exactly as it was on the smaller board.  Promotion is
# zero-sum - every net moved to the front pushes every other net back - so
# "these nets also travel a long way" is not an argument for promoting
# them unless they travel further than what they displace.  Four stands,
# now on this board's evidence rather than the old board's.
LONG_HAUL_N = int(os.environ.get("LONG_HAUL_N", 4))
LONG_HAUL = set(sorted(
    (n for n in netdoc["nets"] if n not in POWER_NETS),
    key=_pad_span, reverse=True)[:LONG_HAUL_N])

if os.environ.get("ORDER_LOG"):
    # Which nets are actually promoted, and what is just below the cut.
    # LONG_HAUL is a fixed-size list over a board whose net count has grown
    # (the mute loom alone added six board-spanning two-pad nets), so "the
    # four widest" is not necessarily still the four this mechanism was
    # written to protect.  Cheap to look rather than assume.
    _sp = sorted(((_pad_span(n), n) for n in netdoc["nets"]
                  if n not in POWER_NETS), reverse=True)
    print("  route order: promoting %s" % ", ".join(sorted(LONG_HAUL)))
    for _v, _n in _sp[:10]:
        print("    %-12s span %6.1f units%s"
              % (_n, _v, "  <- promoted" if _n in LONG_HAUL else ""))


# Nets promoted to the front of the route order because a previous attempt
# could not finish them.  Filled in by route_with_ripup().
ROUTE_PRIORITY = []


def route_order(n):
    """Supply rails and long-haul nets first, then IC pins, then everything
    else by size.

    An SOIC pad can only break out sideways, so if the general nets take
    those channels first the op-amp pins are trapped - hence IC-touching
    nets ahead of the rest.  GND/+15V/-15V go even earlier, ahead of that:
    GND alone touches a dozen-plus pads including several IC
    ground-reference pins, and routing it last (its previous position,
    sorted to the end by ascending member count) meant every other IC net
    had already claimed the cells nearest those pins by the time GND got a
    turn - the failure mode that showed up first (U1D.12 or U2D.12, an
    op-amp's grounded '+' input, unreachable) while widening the board for
    the new front-panel pots.  Reversing size order for *every* IC-touching
    net traded that for a new set of casualties among small nets that used
    to route early precisely because they were small (R4.1's net among
    them) - so only the genuinely wide-reaching supply nets jump the queue;
    everything else keeps the original smallest-first order, which is what
    let small point-to-point nets thread through gaps before they closed.

    The *_PRE nets (each filter output to its volume pot) are a second,
    different case that member-count alone can't see: HIGH_PRE/MID_PRE/
    LOW_PRE have only 2 members each - the smallest, lowest-priority nets
    by the general rule - but each one has to cross nearly the full width
    of the board, from the output stage to the front-panel pot row, same as
    a big multi-pad net does for a different reason. Routed last (its
    default position under "smallest first"), a *_PRE net can find every
    cell along that long corridor already claimed by nets that route more
    locally - the actual cause of MID_PRE (VR4.1 to R19.2) reproducibly
    coming back split in two at 420 x 220.

    Which nets those are is now MEASURED from the placement rather than
    listed by name.  It used to name LP1 explicitly, and an earlier attempt
    to generalise it to "any net spanning more than half the board width"
    was reverted for promoting so many nets that it reordered everything
    and produced more failures, not fewer.  Both of those were artefacts of
    a hand-tuned layout that no longer exists: with placement derived per
    run, a hardcoded net name is just a guess about a board that has since
    changed shape.  LONG_HAUL keeps the promotion to the same handful the
    named list did - the widest-reaching nets, whichever they turn out to
    be this time - so the ordering stays as conservative as the version
    that verified clean, without pretending to know the answer in advance."""
    members = netdoc["nets"][n]
    # A net that failed on a previous attempt jumps the whole queue, in the
    # order it failed.  This is the entire mechanism behind rip-up and
    # reroute below: the three tiers under it are hand-reasoned guesses
    # about who will need a channel most, and this one is measurement.
    if n in ROUTE_PRIORITY:
        return (-2, ROUTE_PRIORITY.index(n), 0)
    tier = (-1 if (n in ("GND", "+15V", "-15V") or n in LONG_HAUL)
            else 0 if any(m.startswith("U") for m in members) else 1)
    return (tier, len(members), _ORDER_JITTER.get(n, 0))


# Exact-geometry distance helpers, needed here (not just by verify(), far
# below) because the relaxed retry pass checks a candidate path against
# real copper before committing it, rather than trusting relaxed A* to be
# safe on faith - a bare relaxed retry did once produce an actual overlap
# (a via at -5 mil clearance, not just a false-positive CONTESTED flag).
def d_pt_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def d_seg_seg(a, b, c, d):
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
    d1, d2 = cross(c, d, a), cross(c, d, b)
    d3, d4 = cross(a, b, c), cross(a, b, d)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return 0.0
    return min(d_pt_seg(a[0], a[1], c[0], c[1], d[0], d[1]),
               d_pt_seg(b[0], b[1], c[0], c[1], d[0], d[1]),
               d_pt_seg(c[0], c[1], a[0], a[1], b[0], b[1]),
               d_pt_seg(d[0], d[1], a[0], a[1], b[0], b[1]))


def d_seg_rect(a, b, r):
    if d_pt_rect(a[0], a[1], r) == 0 or d_pt_rect(b[0], b[1], r) == 0:
        return 0.0
    corners = [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]
    return min(d_seg_seg(a, b, corners[i], corners[(i + 1) % 4]) for i in range(4))


def d_rect_rect(p, q):
    return math.hypot(max(p[0] - q[2], q[0] - p[2], 0),
                      max(p[1] - q[3], q[1] - p[3], 0))


def gap(f, g):
    """Copper-to-copper gap between two features, in units."""
    if f["k"] == "rect" and g["k"] == "rect":
        d = d_rect_rect(f["g"], g["g"])
    elif f["k"] == "rect" and g["k"] == "seg":
        d = d_seg_rect(g["g"][0], g["g"][1], f["g"])
    elif f["k"] == "seg" and g["k"] == "rect":
        d = d_seg_rect(f["g"][0], f["g"][1], g["g"])
    elif f["k"] == "rect" and g["k"] == "pt":
        d = d_pt_rect(g["g"][0], g["g"][1], f["g"])
    elif f["k"] == "pt" and g["k"] == "rect":
        d = d_pt_rect(f["g"][0], f["g"][1], g["g"])
    elif f["k"] == "seg" and g["k"] == "seg":
        d = d_seg_seg(f["g"][0], f["g"][1], g["g"][0], g["g"][1])
    elif f["k"] == "seg" and g["k"] == "pt":
        d = d_pt_seg(g["g"][0], g["g"][1], f["g"][0][0], f["g"][0][1],
                     f["g"][1][0], f["g"][1][1])
    elif f["k"] == "pt" and g["k"] == "seg":
        d = d_pt_seg(f["g"][0], f["g"][1], g["g"][0][0], g["g"][0][1],
                     g["g"][1][0], g["g"][1][1])
    else:
        d = math.dist(f["g"], g["g"])
    return d - f["hw"] - g["hw"]


# The exact-geometry pair scans are compiled (geom.c).  The Python below
# stays the reference implementation - it is what the C was transcribed
# from, and GEOM_CHECK=1 runs both and asserts they agree, which is how the
# port was validated on the committed board.
# NOT named GEOM: that is already the probed footprint geometry above, and
# _place_key() hashes it from inside the routing section - so shadowing it
# here would have silently replaced the cache key's footprint dictionary
# with a boolean.
CGEOM = os.environ.get("CGEOM", "c") != "py" and cgeom.available()
CGEOM_CHECK = bool(os.environ.get("CGEOM_CHECK"))


def _feature_bbox(f):
    """Axis-aligned bounds of a feature's geometry, before its half-width."""
    if f["k"] == "rect":
        return f["g"]
    if f["k"] == "seg":
        (ax, ay), (bx, by) = f["g"]
        return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
    return (f["g"][0], f["g"][1], f["g"][0], f["g"][1])


def _expanded_boxes(feats):
    """Each feature's bounding box grown by its own half-width, plus its
    layer mask, as arrays.

    A feature's real copper - a rectangle, or a segment swept by its trace
    width - is always contained in this box, so the box-to-box distance is
    a LOWER BOUND on the copper-to-copper gap.  That is what makes it safe
    to skip pairs with it."""
    n = len(feats)
    x0 = np.empty(n, dtype=np.float64)
    y0 = np.empty(n, dtype=np.float64)
    x1 = np.empty(n, dtype=np.float64)
    y1 = np.empty(n, dtype=np.float64)
    lay = np.empty(n, dtype=np.int64)
    for i, f in enumerate(feats):
        gx0, gy0, gx1, gy1 = _feature_bbox(f)
        hw = f["hw"]
        x0[i], y0[i], x1[i], y1[i] = gx0 - hw, gy0 - hw, gx1 + hw, gy1 + hw
        lay[i] = sum(1 << L for L in f["L"])
    # Ensure contiguous arrays for fast vectorised ops and safe C interop
    return (np.ascontiguousarray(x0), np.ascontiguousarray(y0),
            np.ascontiguousarray(x1), np.ascontiguousarray(y1),
            np.ascontiguousarray(lay))


PAD_POS = {"%s.%s" % (p["ref"], p["num"]): (p["x"], p["y"]) for p in pads}

# GND is NOT routed.  The board carries a ground pour on both layers, every
# SMD ground pad sits in the top pour, every through-hole ground pad ties
# the two pours together by being a plated hole, and stitching vias join
# them elsewhere - so ground is already connected before a single trace is
# drawn.  Routing it as well made the board pay for ground twice, and
# because route_order sends it FIRST it took the best channels on the way.
#
# This is only safe because pour_connectivity() now proves the plane
# actually reaches every ground pad, which nothing checked before.  If that
# check fails, the board is wrong - do not paper over it by routing GND
# again.
_FOREIGN_STATIC = None


def _foreign_static():
    """Copper that cannot move once the parts are placed: pads, mounting
    holes.  Built once and copied.

    pour_connectivity() runs up to a dozen times in a board - six stub
    passes before routing and six after, plus the final check - and
    rebuilding the whole mask each time meant re-rasterising every pad on
    the board to find out something that had not changed since placement.

    Note what is NOT here: silkscreen.  A label is a reason to keep a
    TRACE out, so that "no silk over a trace" holds by construction, and
    no reason at all to keep the pour out - silkscreen printed over a
    ground plane is what every board in the world does.  Building the mask
    from copper rather than from the router's occupancy grid gets that
    right with no special case; the grid version had to be taught it, and
    until it was, U1C.10 and U2B.5 were sealed into pockets whose only
    exit ran under a designator."""
    global _FOREIGN_STATIC
    if _FOREIGN_STATIC is not None:
        return _FOREIGN_STATIC
    m = np.zeros((NLAY, NY, NX), dtype=bool)

    def blk(layers, x0, y0, x1, y1):
        a, b, c, d = cells_in_rect(x0, y0, x1, y1)
        for L in layers:
            m[L, b:d + 1, a:c + 1] = True

    for p in pads:
        if p["net"] == "GND":
            continue                      # the pour joins these, not avoids them
        blk(grid_layers(p["layer"]),
            p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
            p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)
    # Holes take copper on every layer whatever net they belong to.
    _all = list(range(NLAY))
    for hx, hy in MOUNT_HOLES:
        blk(_all, hx - MOUNT_R, hy - MOUNT_R, hx + MOUNT_R, hy + MOUNT_R)
    for hx, hy in POT_BOSSES:
        blk(_all, hx - BOSS_R, hy - BOSS_R, hx + BOSS_R, hy + BOSS_R)
    _FOREIGN_STATIC = m
    return m


def pour_connectivity():
    """Is the ground pour one piece of copper that reaches every GND pad?

    The board has always emitted a GND pour on both layers and never
    checked it - verify() models pads, tracks and vias only.  That gap is
    why GND also had to be ROUTED as an ordinary net: the plane could not
    be relied on, so ground was paid for twice, and the routed copy went
    first and took the best channels.

    The pour is modelled from the REAL copper on the board - pad
    rectangles, committed traces at their own width, via pads, and the
    holes - each grown by the clearance the emitted COPPERAREA actually
    declares.  It used to be modelled from the router's occupancy grid
    instead, which was easy but wrong by a factor of two: `occ` reserves
    CLEAR + MAX_W/2 around every piece of foreign copper because a TRACE
    routed there needs room for its own half-width, and a pour does not -
    it needs clearance and nothing else.  At the values in use that is
    1.6 units of reserved gap against a true 1.0, so every gap on the
    board read 1.2 units narrower than it is, and the pockets that
    produced "the ground pour does not reach N pads" were mostly an
    artefact of that.

    This is accuracy, not optimism, and it is still bounded on the safe
    side: dilate() grows by a BOX, which is a superset of the disc, so
    the blocked region is if anything slightly too large, and the
    POUR_MIN_W erosion below is unchanged.

    Returns (reached-everything, unreached pads, the reached-cell mask).
    Callers need that last one: to connect a pad the plane missed you have
    to route to copper that is genuinely PART of the plane, not merely to
    the nearest cell that happens to be ground - the pad's own keepout is
    ground, and routing to it connects nothing."""
    foreign = _foreign_static().copy()

    def _block(layers, x0, y0, x1, y1):
        a, b, c, d = cells_in_rect(x0, y0, x1, y1)
        for L in layers:
            foreign[L, b:d + 1, a:c + 1] = True

    # Every non-GND trace, at its own width.  This was 280000 interpreter
    # round trips a run - the biggest block of Python left in a production
    # run - so it is compiled (geom.c).  The Python below is the reference
    # it was transcribed from, and CGEOM_CHECK=1 stamps both and asserts the
    # masks come out bit-identical.
    _segs = []
    for layer, pts, net in ROUTED:
        if net == "GND":
            continue
        hw = net_width(net) / 2
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            _segs.append((LAYER_GRID[layer], ax, ay, bx, by, hw))

    def _stamp_segs_py(dst):
        for _L, _ax, _ay, _bx, _by, _hw in _segs:
            n = max(1, int(math.dist((_ax, _ay), (_bx, _by)) / (GRID / 2)))
            for i in range(n + 1):
                cx = _ax + (_bx - _ax) * i / n
                cy = _ay + (_by - _ay) * i / n
                a, b, c, d = cells_in_rect(cx - _hw, cy - _hw,
                                           cx + _hw, cy + _hw)
                dst[_L, b:d + 1, a:c + 1] = True

    if CGEOM and not CGEOM_CHECK:
        cgeom.block_segments(foreign.view(np.uint8), _segs, GRID)
    else:
        _before = foreign.copy()
        _stamp_segs_py(foreign)
        if CGEOM:
            _c = np.ascontiguousarray(_before)
            cgeom.block_segments(_c.view(np.uint8), _segs, GRID)
            assert np.array_equal(_c, foreign), (
                "geom.c and the Python pour stamping disagree: %d cells"
                % int((_c != foreign).sum()))

    for vx, vy, vnet in VIAS:
        if vnet != "GND":
            _block(list(range(NLAY)), vx - VIA_PAD / 2, vy - VIA_PAD / 2,
                   vx + VIA_PAD / 2, vy + VIA_PAD / 2)

    # POUR_CLEAR is the clearanceWidth written into the COPPERAREA shape
    # itself, so this is the gap the importer will actually hold.
    _cc = int(math.ceil(POUR_CLEAR / GRID))
    free = ~np.stack([dilate(foreign[L], _cc) for L in range(NLAY)])
    # A pour is only connected where it is WIDE enough to exist.  Without
    # this, a one-cell neck - 0.06 mm - counts as a connection and the fab
    # simply will not make it.  Eroding by POUR_MIN_W/2 means only necks at
    # least that wide survive to carry connectivity.
    narrow = np.stack([dilate(~free[L], int(math.ceil(POUR_MIN_W / 2 / GRID)))
                       for L in range(NLAY)])
    poured = (free & ~narrow).astype(np.uint8)
    edge = int(math.ceil(2.0 / GRID))            # the pour inset from the outline
    poured[:, :edge, :] = 0
    poured[:, -edge:, :] = 0
    poured[:, :, :edge] = 0
    poured[:, :, -edge:] = 0

    # Where the layers are tied together: any plated hole on GND, and
    # every GND via.  These are through-hole, so a joint ties ALL of them -
    # which on the 4-layer stackup is what makes a single via next to an
    # SMD ground pad connect it straight down to the Inner1 plane.
    joint = np.zeros((NLAY, NY, NX), dtype=np.uint8)
    for p in pads:
        if p["net"] == "GND" and p["layer"] == MULTI:
            a, b, c, d = cells_in_rect(p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                                       p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)
            joint[:, b:d + 1, a:c + 1] = 1
            poured[:, b:d + 1, a:c + 1] = 1
    for vx, vy, vnet in VIAS:
        if vnet == "GND":
            a, b, c, d = cells_in_rect(vx - VIA_PAD / 2, vy - VIA_PAD / 2,
                                       vx + VIA_PAD / 2, vy + VIA_PAD / 2)
            joint[:, b:d + 1, a:c + 1] = 1
            poured[:, b:d + 1, a:c + 1] = 1

    # A routed GND trace is real copper and joins whatever it touches,
    # whether or not it is as wide as the pour's minimum.  It must be put
    # back AFTER the erosion, not before: a stub threading a 0.5 mm channel
    # between two SOIC pads is exactly the geometry the erosion is there to
    # delete, and eroding it away made every plane stub the router
    # committed count for nothing.  R1.2 was routed to the plane on all six
    # passes and reported unreached on all six.
    # Stamped at the trace's real WIDTH, not as a centreline: the flood is
    # 4-connected, and a chamfered 45 degrees segment sampled as single
    # cells steps diagonally, so a centreline the router had committed
    # left a chain of cells the flood could not walk along.  C7.2 and
    # U1D.12 were routed to the plane on every pass and reported unreached
    # on every pass.  Half a trace width is ~3 cells, which also matches
    # what the copper physically covers.
    _tw = int(math.ceil(net_width("GND") / 2 / GRID))
    for layer, pts, net in ROUTED:
        if net != "GND":
            continue
        L = LAYER_GRID[layer]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            n = max(1, int(math.dist((ax, ay), (bx, by)) / (GRID / 2)))
            for i in range(n + 1):
                x = int(round((ax + (bx - ax) * i / n) / GRID))
                y = int(round((ay + (by - ay) * i / n) / GRID))
                poured[L, max(0, y - _tw):y + _tw + 1,
                       max(0, x - _tw):x + _tw + 1] = 1

    gnd_pads = [p for p in pads if p["net"] == "GND"]
    if not gnd_pads:
        return True, [], poured
    cells = {}
    for p in gnd_pads:
        cs = [(L, x, y) for (L, x, y) in core_cells(p)]
        cells["%s.%s" % (p["ref"], p["num"])] = cs
        for L, x, y in cs:
            poured[L, y, x] = 1
    seed = cells["%s.%s" % (gnd_pads[0]["ref"], gnd_pads[0]["num"])]
    seen = croute.flood(poured, joint, seed, NY, NX)
    missed = [k for k, cs in cells.items()
              if not any(seen[L, y, x] for (L, x, y) in cs)]
    return not missed, missed, seen


PLANE_LOG = bool(os.environ.get("PLANE_LOG"))

# ==========================================================================
#  ground plane stubs
# ==========================================================================
# A pour cannot squeeze everywhere.  Between two adjacent SOIC pads there is
# 2.5 units of gap, and a pour needs clearance from both, so the ground pins
# of the op-amps sit in a pocket the plane cannot reach - which is exactly
# why a human drops a via right at such a pin rather than hoping.
#
# So: pour first, then find the ground pads the plane genuinely missed, and
# give each one a SHORT route to copper that is already part of the plane.
# This is the whole of GND's routing - a few stubs a few millimetres long,
# instead of a tree spanning the board.
#
# This runs TWICE, and the first time is the important one.  Running it only
# after the signal nets simply swapped one problem for its mirror image:
# GND used to route FIRST and take the best channels from everything else,
# and running the stubs last left the op-amp ground pins - U1C.10, U2C.10,
# U1D.12, U2B.5 - with nothing but corridors the signal nets had already
# spent.  Which pads sit in a structural pocket is knowable before any
# signal net is routed, because it is a fact about the FOOTPRINTS: pour the
# board with only pads on it, and whatever the plane cannot reach then is a
# geometry problem, not a congestion one.  Those stubs get cut while the
# channels are still free; the second pass then picks up anything that only
# became isolated once the signal nets were in.
def pad_plane_via(p, gnid):
    """Drop a via straight onto a stranded ground pad.

    This is what a person does, and it is what the plane is FOR: the pad
    is ground, the plane is ground, and they are 0.2 mm apart through the
    board.  There is nothing to route.

    The router would not do it, and the reason is a lesson this file has
    already learned once at the next level up ("Do not model the pour from
    `occ`").  `via_ok()` reads the ROUTER's occupancy grid, and that grid
    carries dilated KEEPOUT RINGS - CLEAR + MAX_W/2 + GRID around every
    foreign pad, sized so a TRACE routed there has room for its own
    half-width - plus `contested`, which marks any cell where two nets'
    rings merely overlap.  Between two SOIC pads almost every cell is
    contested, so `via_ok()` says no.

    The real geometry says yes, with room to spare.  A SOIC-14 pad is
    2.5 units tall on a 5.0 pitch, so the neighbouring pad's near edge is
    3.75 units from this pad's centre; a via pad reaches 1.4.  That is a
    2.35-unit gap against a 0.8-unit rule - 2.9x the margin - and the
    neighbour is on the TOP layer only while the via's job is on Inner1.

    So this checks the same exact geometry verify() does
    (path_clearance_ok) plus the drill rules, and ignores the router's
    bookkeeping entirely.  Returns True if a via was placed."""
    if PLANE_L < 0:
        return False
    global OCC_VERSION
    step = GRID * 2
    cands = [(p["x"], p["y"])]
    # then just off-centre, still on or touching the pad, in case the
    # centre is taken by a drill that is already there
    for k in range(1, 5):
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1),
                       (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cands.append((p["x"] + dx * k * step, p["y"] + dy * k * step))
    why = []
    for vx, vy in cands:
        vx = round(vx / GRID) * GRID
        vy = round(vy / GRID) * GRID
        cx, cy = int(round(vx / GRID)), int(round(vy / GRID))
        if not (1 <= cx < NX - 1 and 1 <= cy < NY - 1):
            why.append("off-board")
            continue
        if not hole_ok(cx, cy):
            why.append("drill keepout")
            continue
        # hole to hole is a property of the DRILL, not of the net, so a
        # same-net via already there still has to be cleared.
        if any(math.dist((vx, vy), (ox, oy)) < VIA_DRILL + MIN_HOLE_GAP
               for ox, oy, _ in VIAS):
            why.append("hole to hole")
            continue
        if any(math.dist((vx, vy), (hx, hy)) < VIA_DRILL / 2 + MOUNT_R + MIN_HOLE_GAP
               for hx, hy in MOUNT_HOLES):
            why.append("mounting hole")
            continue
        if not path_clearance_ok("GND", [(vx, vy)], []):
            why.append("clearance")
            continue
        VIAS.append((vx, vy, "GND"))
        stamp_disc(MULTI, vx, vy, VIA_DIL, gnid)
        stamp_hole(vx, vy)
        VIA_MEMO.clear()
        OCC_VERSION += 1
        if PLANE_LOG:
            print("  plane via %s.%s at (%.1f, %.1f), %.1f units off the pad"
                  % (p["ref"], p["num"], vx, vy,
                     math.dist((vx, vy), (p["x"], p["y"]))), flush=True)
        return True
    if PLANE_LOG:
        import collections as _c
        print("  plane via %s.%s: no site in %d candidates (%s)"
              % (p["ref"], p["num"], len(cands),
                 ", ".join("%s x%d" % kv for kv in _c.Counter(why).most_common())),
              flush=True)
    return False


def plane_stubs():
    _hopeless = set()
    for _pass in range(6):
        _ok, _missed, _seen = pour_connectivity()
        if _ok:
            break
        _gnid = NETID["GND"]
        _progress = False
        # A pad that found no route at all can only become routable if the
        # plane grew underneath it, which only happens when another stub
        # commits.  Without this the six passes re-run the same hopeless
        # full-grid A* six times over, and a failing A* is the most expensive
        # thing the router does.
        _missed = [m for m in _missed if m not in _hopeless]
        for _name in _missed:
            _ref, _, _num = _name.rpartition(".")
            _p = next((q for q in pads if q["ref"] == _ref and q["num"] == _num), None)
            if _p is None:
                continue
            # A via on the pad first.  It is shorter, lower inductance and
            # what a person would do; the A* below is the fallback for a
            # pad that genuinely has no room for one.
            if pad_plane_via(_p, _gnid):
                _progress = True
                _hopeless.discard(_name)
                continue
            # Every piece of copper that is genuinely part of the plane and
            # lies near the pad, on EITHER layer, offered to A* at once - plus
            # the pads of every ground pin the plane already reaches.
            #
            # Two mistakes were made here in turn.  Restricting the target to
            # the pad's own layer was the first: around an op-amp's ground pin
            # the top pour is chopped up by the neighbouring pins while the
            # bottom layer is nearly solid ground, and the obvious move - the
            # one a person makes without thinking - is a via straight down.
            # Picking the single NEAREST plane cell was the second: nearest is
            # not cheapest to reach, and a pad whose closest plane cell is
            # walled off simply failed when a cell slightly further along an
            # open channel was free.
            #
            # Reached GROUND PADS are targets in their own right.  Ground is
            # one net: tying a bypass cap's ground pin to the op-amp ground
            # pin beside it is exactly as good as tying it to the pour, and a
            # 40-mil pad is a far easier thing for the router to enter than a
            # sliver of plane that survived the min-width erosion.
            _px, _py = _p["x"] / GRID, _p["y"] / GRID
            _anchored = set()
            for _q in pads:
                if _q["net"] != "GND" or _q is _p:
                    continue
                _qc = core_cells(_q)
                if any(_seen[L, y, x] for (L, x, y) in _qc):
                    _anchored |= _qc
            # One window, not an escalating series.  The reached ground pads
            # are already board-wide targets, so widening the pour window buys
            # very little - and a FAILING A* is the most expensive thing the
            # router does (it drains the queue over the whole reachable grid),
            # so each extra attempt at a pad that has no escape costs seconds.
            _r = 160
            _x0, _x1 = max(0, int(_px - _r)), min(NX, int(_px + _r) + 1)
            _y0, _y1 = max(0, int(_py - _r)), min(NY, int(_py + _r) + 1)
            _tgt, _best = set(_anchored), None
            # ROUTABLE layers only.  This used to read `for _L in (0, 1)`,
            # which was "both layers" on a two-layer board and is Top plus
            # the GND PLANE on a four-layer one - so the target set filled
            # up with plane cells A* can never enter (nothing routes on the
            # plane) while Inner2 and Bottom were never looked at at all.
            for _L in ROUTE_L:
                _ys, _xs = np.nonzero(_seen[_L, _y0:_y1, _x0:_x1])
                if not len(_xs):
                    continue
                _xs, _ys = _xs + _x0, _ys + _y0
                _tgt |= set(zip([_L] * len(_xs), _xs.tolist(), _ys.tolist()))
                _d = (_xs - _px) ** 2 + (_ys - _py) ** 2
                _i = int(np.argmin(_d))
                if _best is None or _d[_i] < _best[0]:
                    _best = (_d[_i], int(_xs[_i]), int(_ys[_i]))
            # And with a plane in the stackup, ANY cell that has room for a
            # via is a connection to it - the plane is directly below, and
            # a through-hole via ties every layer.  That is the whole point
            # of the plane, and without this the stubs cannot use it: they
            # would still be hunting for a sliver of pour on a signal
            # layer, which is the geometry that produced "the ground pour
            # does not reach N pad(s)" in the first place.
            #
            # Computed as a mask rather than a via_ok() call per cell: the
            # window is 320 x 320 and via_ok does a numpy window op each
            # time.  Same rule, two dilations.
            _via_cells = set()
            if PLANE_L >= 0:
                _r_v = int(math.ceil(VIA_EXTRA / GRID))
                _room = None
                for _L in ROUTE_L:
                    _sub = OCC[_L, _y0:_y1, _x0:_x1]
                    _bad = ((_sub != 0) & (_sub != _gnid)) | \
                        CONTESTED[_L, _y0:_y1, _x0:_x1].astype(bool)
                    _bad = dilate(_bad, _r_v)
                    _room = _bad if _room is None else (_room | _bad)
                _ok = (~_room) & (_seen[PLANE_L, _y0:_y1, _x0:_x1] != 0)
                _ys, _xs = np.nonzero(_ok)
                if len(_xs):
                    _xs, _ys = _xs + _x0, _ys + _y0
                    _d = (_xs - _px) ** 2 + (_ys - _py) ** 2
                    # Only the nearest few hundred: A* wants a target SET,
                    # not the whole board, and the far ones are never the
                    # answer.
                    _keep = np.argsort(_d)[:400]
                    for _L in ROUTE_L:
                        _via_cells |= set(zip([_L] * len(_keep),
                                              _xs[_keep].tolist(),
                                              _ys[_keep].tolist()))
                    _i = int(_keep[0])
                    if _best is None or _d[_i] < _best[0]:
                        _best = (_d[_i], int(_xs[_i]), int(_ys[_i]))
                    _tgt |= _via_cells
            if not _tgt:
                continue
            _anchor = ((_best[1], _best[2]) if _best else
                       min(_tgt, key=lambda c: (c[1] - _px) ** 2
                           + (c[2] - _py) ** 2)[1:])
            _path = astar(core_cells(_p), _tgt, _gnid, _anchor, 0.0, None)
            _how = "strict"
            if _path is None:
                _path = astar(core_cells(_p), _tgt, _gnid, _anchor, 0.0,
                              None, relaxed=True)
                _how = "relaxed"
            if _path is None:
                _hopeless.add(_name)
                if PLANE_LOG:
                    _cc = core_cells(_p)
                    _free = [(L, x + dx, y + dy) for (L, x, y) in _cc
                             for (dx, dy) in ((1, 0), (-1, 0), (0, 1), (0, -1))
                             if (L, x + dx, y + dy) not in _cc
                             and 0 <= x + dx < NX and 0 <= y + dy < NY
                             and occ[L][y + dy, x + dx] in (0, _gnid)
                             and not contested[L][y + dy, x + dx]]
                    _nd = min(((c[1] - _px) ** 2 + (c[2] - _py) ** 2)
                              for c in _tgt) ** 0.5
                    print("  plane stub %s at (%.1f,%.1f) L%d: no path to "
                          "%d plane cells (nearest %.1f units, %d free "
                          "neighbours, via_ok=%s)"
                          % (_name, _p["x"], _p["y"], _p["layer"], len(_tgt),
                             _nd * GRID, len(_free),
                             any(via_ok(x, y, _gnid) for (L, x, y) in _cc)),
                          flush=True)
                continue
            _r, _v, _pl = path_geometry(_path)
            # If the stub ended on a via site rather than on existing pour,
            # the via is the connection - drill it.  commit_path only makes
            # vias where the PATH changed layer, and a path to the plane
            # cannot change layer onto it.
            _end = _path[-1]
            _drill = (_end in _via_cells and _end not in _anchored
                      and not _seen[_end[0], _end[2], _end[1]])
            if _drill:
                _v = list(_v) + [(_end[1] * GRID, _end[2] * GRID)]
            if (path_clearance_ok("GND", _v, _pl)
                    and commit_path("GND", _gnid, _r, _v, _pl)):
                _progress = True
                _hopeless.clear()
                if PLANE_LOG:
                    print("  plane stub %s: %s path committed (%d cells)"
                          % (_name, _how, len(_path)), flush=True)
            elif PLANE_LOG:
                print("  plane stub %s: %s path failed clearance"
                      % (_name, _how), flush=True)
        if not _progress:
            break


# --------------------------------------------------------------------------
#  exact-geometry features, and the split-net test built on them
# --------------------------------------------------------------------------
def _feature_arrays():
    """Every feature's expanded bounding box, net and layer mask, as arrays.

    This is what makes the pairwise checks below affordable.  They are
    genuinely O(n^2) in the pairs they must CONSIDER - roughly 2.9 million
    of them here - but only a handful of those pairs are anywhere near each
    other, and exact segment-to-segment distance is far too expensive to
    spend on the rest (it was 28 of the 38 seconds a full run took).

    Distance between expanded bounding boxes is a lower bound on the real
    gap, so a pair whose boxes are already further apart than the clearance
    rule cannot possibly violate it.  Skipping those is exact, not an
    approximation - the surviving pairs still get the same exact-geometry
    test they always did."""
    n = len(FEATURES)
    x0 = np.empty(n); y0 = np.empty(n); x1 = np.empty(n); y1 = np.empty(n)
    netid = np.empty(n, dtype=np.int64)
    layer = np.empty(n, dtype=np.int64)
    seen = {}
    for i, f in enumerate(FEATURES):
        bx0, by0, bx1, by1 = _feature_bbox(f)
        hw = f["hw"]
        x0[i], y0[i], x1[i], y1[i] = bx0 - hw, by0 - hw, bx1 + hw, by1 + hw
        netid[i] = seen.setdefault(f["net"], len(seen))
        layer[i] = sum(1 << L for L in f["L"])
    return x0, y0, x1, y1, netid, layer


def _near_pairs(i, arr, limit):
    """Indices j > i whose expanded box is within `limit` of feature i."""
    x0, y0, x1, y1, netid, layer = arr
    j = slice(i + 1, None)
    dx = np.maximum(np.maximum(x0[j] - x1[i], x0[i] - x1[j]), 0.0)
    dy = np.maximum(np.maximum(y0[j] - y1[i], y0[i] - y1[j]), 0.0)
    return np.nonzero((dx * dx + dy * dy <= limit * limit)
                      & (layer[j] & layer[i] != 0))[0] + i + 1


# These live here, above the routing section, because the rip-up loop needs
# them.  Scoring an attempt by the ROUTER's own bookkeeping is scoring the
# wrong thing: the router works on a 0.25-unit grid and thinks in cells, and
# it will happily report a net finished that the exact-geometry checker
# then reports in two pieces.  The first rip-up run did exactly that - three
# attempts, "0 unrouted" on the third, and verify() found TP1 split.  The
# loop now optimises the same measure the checker applies, so it cannot
# declare victory on a board the checker will fail.
FEATURES = []
PAD_FEATURES = []


def build_features():
    """Rebuild the exact-geometry feature list from the current copper.

    Also the ONLY place the `gap()` memo needs clearing: `gap()` keys on
    feature-object identity, and this is where the objects are replaced.
    There is deliberately no gap() memo to clear.  One keyed on
    `id(feature)` was tried and reverted: path_clearance_ok(), plane_stubs()
    and the silk check all build their feature dicts fresh per call, and
    CPython recycles the addresses of freed objects, so the key collides
    with unrelated pairs.  Measured, 4965 of 4965 cache hits returned the
    wrong gap."""
    FEATURES.clear()
    for p in pads:
        FEATURES.append(dict(net=p["net"], k="rect", hw=0.0,
                             L=set(ALL_COPPER) if p["layer"] == MULTI else {p["layer"]},
                             g=(p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                                p["x"] + p["w"] / 2, p["y"] + p["h"] / 2),
                             tag="%s.%s" % (p["ref"], p["num"])))
    PAD_FEATURES[:] = list(FEATURES)
    for layer, pts, name in ROUTED:
        for a, b in zip(pts, pts[1:]):
            FEATURES.append(dict(net=name, k="seg", hw=net_width(name) / 2,
                                 L={layer}, g=(a, b), tag="track"))
    for x, y, name in VIAS:
        FEATURES.append(dict(net=name, k="pt", hw=VIA_PAD / 2, L=set(ALL_COPPER),
                             g=(x, y), tag="via"))


def _silk_over_copper(silks):
    """{silk index: problem text} for labels sitting on top-layer copper.

    One problem per label, and it must be the FIRST offender in scan order
    - tracks in ROUTED order (segment by segment) before vias in VIAS order
    - because that is what the Python reported and verify()'s output is
    compared line for line across changes.

    This was the last un-prefiltered pairwise loop in verify(): every silk
    box against every top-layer track segment, ~175000 exact rect-to-segment
    distances a run, which is why porting only the clearance and
    connectivity scans bought so much less than the profile suggested.
    """
    others, tags = [], []
    for layer, pts, name in ROUTED:
        if layer != TOP:
            continue
        hw = net_width(name) / 2
        for a, b in zip(pts, pts[1:]):
            others.append(dict(k="seg", hw=hw, L={TOP}, g=(a, b), net=name))
            tags.append(("silk '%s' crosses a %s track", name))
    for x, y, name in VIAS:
        others.append(dict(k="pt", hw=VIA_PAD / 2, L={TOP}, g=(x, y),
                           net=name))
        tags.append(("silk '%s' sits over a via (%s)", name))
    boxes = [dict(k="rect", hw=0.0, L={TOP}, g=(b[0], b[1], b[2], b[3]),
                  net=None) for b in silks]
    if CGEOM and not CGEOM_CHECK:
        first = cgeom.cross_first(boxes, others, 0.0, 0.0)
    else:
        first = []
        for box in boxes:
            hit = -1
            for j, o in enumerate(others):
                if gap(box, o) < 0:
                    hit = j
                    break
            first.append(hit)
        if CGEOM_CHECK and CGEOM:
            c = list(cgeom.cross_first(boxes, others, 0.0, 0.0))
            assert c == list(first), (
                "geom.c and the Python silk scan disagree: %r vs %r"
                % (c, first))
    out = {}
    for i, j in enumerate(first):
        if j >= 0:
            fmt, name = tags[j]
            out[i] = fmt % (silks[i][4], name)
    return out


def _clearance_pairs():
    """Feature pairs that break CLEAR: shared layer, different nets.

    The compiled scan and the Python below are the same algorithm; the
    Python is the reference and CGEOM_CHECK=1 asserts they return the same
    set.  Do NOT let them drift - the whole value of this checker is that
    it does not reuse the router's bookkeeping, so it has to be the exact
    geometry in both paths."""
    if CGEOM and not CGEOM_CHECK:
        return [tuple(p) for p in cgeom.pair_scan(FEATURES, CLEAR, 1e-9,
                                                  False)]
    arr = _feature_arrays()
    netid = arr[4]
    out = []
    for i, f in enumerate(FEATURES):
        for j in _near_pairs(i, arr, CLEAR):
            if netid[j] == netid[i]:
                continue
            if gap(f, FEATURES[j]) < CLEAR - 1e-9:
                out.append((i, j))
    if CGEOM_CHECK and CGEOM:
        c = sorted(tuple(p) for p in
                   cgeom.pair_scan(FEATURES, CLEAR, 1e-9, False))
        assert c == sorted(out), (
            "geom.c and the Python clearance scan disagree: "
            "%d vs %d pairs" % (len(c), len(out)))
    return out


def _touching_pairs():
    """Same-net feature pairs whose copper actually touches."""
    if CGEOM and not CGEOM_CHECK:
        return [tuple(p) for p in cgeom.pair_scan(FEATURES, 1e-6, 1e-9, True)]
    arr = _feature_arrays()
    fnet = arr[4]
    out = []
    for i, f in enumerate(FEATURES):
        for j in _near_pairs(i, arr, 1e-6):
            if fnet[j] == fnet[i] and gap(f, FEATURES[j]) <= 1e-9:
                out.append((i, j))
    if CGEOM_CHECK and CGEOM:
        c = sorted(tuple(p) for p in
                   cgeom.pair_scan(FEATURES, 1e-6, 1e-9, True))
        assert c == sorted(out), (
            "geom.c and the Python connectivity scan disagree: "
            "%d vs %d pairs" % (len(c), len(out)))
    return out


def split_nets():
    """Nets whose pads are not all one piece of touching copper, by exact
    geometry.  Returns {net: [[tag, ...], ...]}."""
    parent = list(range(len(FEATURES)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i, j in _touching_pairs():
        parent[find(i)] = find(j)
    bypad = {}
    for i, f in enumerate(FEATURES):
        if f in PAD_FEATURES and f["net"] and f["net"] not in PLANE_NETS:
            bypad.setdefault(f["net"], []).append((i, f["tag"]))
    out = {}
    for name, items in bypad.items():
        groups = {}
        for i, tag in items:
            groups.setdefault(find(i), []).append(tag)
        if len(groups) > 1:
            out[name] = list(groups.values())
    return out


# ==========================================================================
#  routing, with rip-up and reroute
# ==========================================================================
# The board is snapshotted here, after every fixed reservation (holes, pad
# keepouts, silkscreen) and before a single trace exists, so a routing
# attempt can be thrown away and redone from a clean grid in O(grid)
# instead of being unpicked.
OCC0 = OCC.copy()
CON0 = CONTESTED.copy()
# Drills that exist before any via: the mounting holes, the pot locating
# bosses, and every plated through-hole pad.
for _hx, _hy in MOUNT_HOLES:
    stamp_hole(_hx, _hy)
for _hx, _hy in POT_BOSSES:
    stamp_hole(_hx, _hy)
for _p in pads:
    if _p["layer"] == MULTI:
        stamp_hole(_p["x"], _p["y"])
HOLE0 = HOLE_KEEP.copy()


def reset_routing():
    OCC[:] = OCC0
    CONTESTED[:] = CON0
    HOLE_KEEP[:] = HOLE0
    VIA_MEMO.clear()
    ROUTED.clear()
    VIAS.clear()


def route_pass():
    """One complete attempt: plane stubs, every signal net, the relaxed
    retries, plane stubs again, stitching vias.  Returns the nets it could
    not finish."""
    # FANOUT FIRST.  Every SMD ground pad gets its own via to the plane
    # before a single signal net is routed.
    #
    # This is standard practice and it is also the answer to how the last
    # two pads kept failing.  Repairing ground AFTERWARDS cannot work once
    # the traces are down: the diagnostic said so in as many words - all 33
    # candidate via sites at Q1.2 and U2D.12 refused on real clearance,
    # not on the router's bookkeeping - because signal traces had been
    # routed hard against those pads and no 0.71 mm via pad plus 0.2 mm of
    # clearance fits anywhere near them any more.  Nothing threads to a pad
    # that is boxed in; something else has to move, and the cheapest
    # "something else" is a trace that has not been routed yet.
    #
    # Placing the via first turns the problem inside out.  The via becomes
    # copper the signal nets route AROUND, which is exactly what reserving
    # a fanout is for, and ground stops depending on whatever room happens
    # to be left over.  A through-hole pad needs none of this - it is
    # already on every layer, plane included.
    if PLANE_L >= 0:
        _gnid0 = NETID["GND"]
        for _p in pads:
            if _p["net"] == "GND" and _p["layer"] != MULTI:
                pad_plane_via(_p, _gnid0)

    # Then the structural stubs, for anything fanout could not reach - see
    # the note above plane_stubs().
    plane_stubs()

    FAILED = []
    RETRY = []      # strict-pass failures, retried once below with relaxed margins
    for name in sorted(netdoc["nets"], key=route_order):
        if name in PLANE_NETS:
            continue
        nid = NETID[name]
        # a wide net can't rely on a foreign pad's keepout being sized for it -
        # that keepout is deliberately tight at the IC pins - so it independently
        # checks a wider neighbourhood while pathfinding.  0 for signal nets keeps
        # them exactly as tight as before, preserving SOIC pin-escape routing.
        # The check is a mask built once per net (cheap - only the 3 power nets
        # need one at all), not recomputed at every cell A* visits.
        route_extra = max(0.0, (net_width(name) - SIG_W) / 2)
        if route_extra > 0:
            r_cells = int(math.ceil(route_extra / GRID))
            # EVERY layer, not (0, 1).  This is handed straight to the C
            # router, which indexes it as (NLAY, NY, NX); a two-element
            # list on a four-layer board is an out-of-bounds read, and it
            # segfaulted _router.so intermittently rather than reliably,
            # because the overrun usually lands in mapped memory.
            blocked_extra = [dilate((occ[L] != 0) & (occ[L] != nid), r_cells)
                             for L in range(NLAY)]
        else:
            blocked_extra = None
        mine = [p for p in pads if p["net"] == name]
        if len(mine) < 2:
            continue
        connected = core_cells(mine[0])
        done = [mine[0]]
        todo = mine[1:]
        while todo:
            tgt = min(todo, key=lambda p: min(math.dist((p["x"], p["y"]),
                                                        (q["x"], q["y"])) for q in done))
            tc = core_cells(tgt)
            tx = int(round(tgt["x"] / GRID))
            ty = int(round(tgt["y"] / GRID))
            path = astar(connected, tc, nid, (tx, ty), route_extra, blocked_extra)
            if path is None:
                RETRY.append((name, nid, route_extra, blocked_extra, tgt))
                todo.remove(tgt)
                done.append(tgt)
                continue
            if not emit_path(path, name, nid):
                # A via on the path cannot be drilled where it landed.
                # Same handling as an outright routing failure: hand it to
                # the relaxed pass, which will find a different way round.
                RETRY.append((name, nid, route_extra, blocked_extra, tgt))
                todo.remove(tgt)
                done.append(tgt)
                continue
            connected |= set(path) | tc
            todo.remove(tgt)
            done.append(tgt)

    # Second (and third, ...) pass over whatever the strict pass couldn't
    # reach.  A miss there often means CONTESTED - not real copper, just two
    # nets' conservative dilated margins overlapping over a still-empty cell -
    # was the only thing in the way; own_dil already carries CLEAR + MAX_W/2 +
    # GRID of real margin, so a contested cell often still has adequate actual
    # clearance.  Retried now that the whole board's occupancy is final,
    # against every other pad of the same net (not just the ones the first
    # pass happened to reach) - and re-tried across a few rounds, since a pad
    # that connects on round 1 grows the target for whatever's still isolated
    # on round 2 (a straight single retry left one net in two pieces instead
    # of five - clear progress, but not yet whole; three rounds cleared it).
    # Nothing here is trusted blind: the independent geometric verifier below
    # re-measures exact distances on whatever this finds, same as every other
    # track on the board.
    if os.environ.get("RETRY_LOG"):
        print("  strict pass: %d net-targets needed a relaxed retry" % len(RETRY),
              flush=True)
    for _round in range(3):
        if not RETRY:
            break
        still = []
        for name, nid, route_extra, blocked_extra, tgt in RETRY:
            others = [p for p in pads if p["net"] == name and p is not tgt]
            if not others:
                still.append((name, nid, route_extra, blocked_extra, tgt))
                continue
            connected = set()
            for p in others:
                connected |= core_cells(p)
            tc = core_cells(tgt)
            tx, ty = int(round(tgt["x"] / GRID)), int(round(tgt["y"] / GRID))
            path = astar(connected, tc, nid, (tx, ty), route_extra, blocked_extra, relaxed=True)
            if path is None:
                still.append((name, nid, route_extra, blocked_extra, tgt))
                continue
            runs, via_pts, polys = path_geometry(path)
            if not (path_clearance_ok(name, via_pts, polys)
                    and commit_path(name, nid, runs, via_pts, polys)):
                still.append((name, nid, route_extra, blocked_extra, tgt))
        RETRY = still
    for name, nid, route_extra, blocked_extra, tgt in RETRY:
        FAILED.append("%s: %s.%s unreachable" % (name, tgt["ref"], tgt["num"]))

    # Second pass: anything the signal nets isolated on their way through.
    plane_stubs()



    # ==========================================================================
    #  ground stitching vias
    # ==========================================================================
    # Every through-hole GND pad (terminal blocks, all five pots) already ties
    # the top and bottom copper pours together, just by being a plated hole -
    # but the SMD-only ground connections (R1/R3/R13's Q-setting/bias returns)
    # rely solely on whatever single via the router happened to place while
    # routing GND as an ordinary signal.  A deliberate second via right next to
    # each one lowers the local ground-plane impedance exactly where the board
    # has the least of it already reinforced - most worth doing near R1, the
    # input stage's ground reference, where the signal is at its most
    # vulnerable to hum pickup before any gain stage.  Added after all routing
    # (including retries) is finished, each candidate checked with the same
    # strict via_ok() the router itself trusts, so a spot that would actually
    # crowd real copper is skipped rather than forced through.
    GND_STITCH_REFS = ["R1", "R3", "R13"]
    GND_NID = NETID["GND"]
    for _ref in GND_STITCH_REFS:
        _p = next((p for p in pads if p["ref"] == _ref and p["net"] == "GND"), None)
        if _p is None:
            continue
        for _dx, _dy in ((3.0, 0), (-3.0, 0), (0, 3.0), (0, -3.0)):
            _vx, _vy = _p["x"] + _dx, _p["y"] + _dy
            _cx, _cy = int(round(_vx / GRID)), int(round(_vy / GRID))
            # via_ok() is net-aware and so will happily put a GND stitching via
            # right up against a GND via the router already placed - fine for
            # copper, but the FAB still has to drill both, and hole-to-hole
            # spacing is a property of the drill, not of the net.  JLCPCB wants
            # 0.5 mm edge to edge; without this a stitching via landed 0.43 mm
            # from a routed one, which no electrical check would ever object to.
            if any(math.dist((_vx, _vy), (_ox, _oy)) < VIA_DRILL + MIN_HOLE_GAP
                   for _ox, _oy, _ in VIAS):
                continue
            if via_ok(_cx, _cy, GND_NID):
                VIAS.append((_vx, _vy, "GND"))
                stamp_disc(MULTI, _vx, _vy, VIA_DIL, GND_NID)
                stamp_hole(_vx, _vy)
                VIA_MEMO.clear()
                break


    return FAILED


# --------------------------------------------------------------------------
#  rip-up and reroute
# --------------------------------------------------------------------------
# Why this exists, in one measurement.  An SOIC-14's pads are 2.5 units
# apart edge to edge, and a 12 mil trace needs 1.2 + 2 x 0.8 = 2.8 units to
# pass between two of them.  It does not fit.  Every pin on every IC has to
# escape OUTWARD along a channel it shares with its neighbours, so whichever
# net is routed first takes the channel and the rest are locked out - not
# for want of board area, and not for want of a better placement, but
# because single-pass routing meets a pitch that does not admit a second
# trace.  That is why route_order() has grown three separate special cases,
# and why adding parts kept costing whole search campaigns.
#
# The fix is to let a net that failed take the channel back.  This does NOT
# unpick one net at a time: that is where the negotiated-congestion attempt
# deadlocked, because the net that has to move is usually not either of the
# two in conflict.  It throws the entire route away and runs it again with
# the nets that failed promoted to the front of the order.  Each attempt is
# a full route, which is affordable now one costs seconds, and the order is
# LEARNED from what actually failed rather than guessed by sweeping
# ROUTE_SEED across separate processes.
#
# Every attempt is scored with the same measure the search uses - unrouted
# nets plus ground pads the plane cannot reach - and the best attempt is
# what gets kept, so a round that makes things worse cannot ship.
RIPUP_ROUNDS = int(os.environ.get("RIPUP_ROUNDS", 6))
RIPUP_LOG = bool(os.environ.get("RIPUP_LOG"))


def _order_cache_file():
    # LONG_HAUL_N belongs in the key.  A learned order is only meaningful
    # against the base order it was learned on top of, and LONG_HAUL_N
    # changes that base - so without it here, an A/B of the knob would
    # start each arm from the order the OTHER arm had learned and measure
    # nothing.  That is precisely how a _rudy fix once got credited to a
    # cached pose computed under the bug.
    #
    # GRID belongs here for the same reason, and more sharply.  It does not
    # affect PLACEMENT, so _place_key() rightly ignores it - but it changes
    # routing completely, and a coarse-grid run is exactly what a search
    # uses to rank cheaply.  Without GRID in this key, ranking at GRID=0.5
    # would write its learned order into the slot the production GRID=0.25
    # run reads, so regenerating the winner would build a DIFFERENT board
    # from the one the search measured - and it would look like the seed
    # simply failed to reproduce.
    # The router's own knobs belong here for exactly the same reason as
    # GRID: they do not move a single part, and they change every route.
    # An A/B of LAYER_BIAS that started each arm from the order the other
    # arm learned would measure the cache, not the change.
    # MAX_EXPAND and RIPUP_ROUNDS belong here for the same reason GRID
    # does, and the case is if anything sharper.  A find_board.py ranking
    # trial runs capped with one rip-up round and, because save_route_order()
    # is unconditional, writes its learned order into the exact slot an
    # uncapped production run reads - so a search silently changes the
    # route the committed board takes, and an A/B of either knob starts
    # each arm from the order the other arm learned and measures the
    # cache.  SWEEP=1 keeps sweeps off the committed artifacts; this is
    # the one committed-board input they could still reach.
    _rt = "%g-%g-%d-%d-%d-%d" % (VIA_COST, LAYER_BIAS, 1 if DIAG_ROUTE else 0,
                                 NLAY, MAX_EXPAND, RIPUP_ROUNDS)
    return os.path.join(PLACE_CACHE, "%s-order%d-lh%d-g%s-r%s.json"
                        % (_place_key(), _ROUTE_SEED, LONG_HAUL_N,
                           repr(GRID).replace(".", "_"), _rt))


def load_route_order():
    """The winning order from a previous run of this exact placement.

    Placement is already cached, so re-running a committed board re-routes
    inputs that have not changed - and the rip-up loop would rediscover the
    same order from scratch, at four to seven full routes a time.  The
    order is a pure function of the placement and the route seed, so it
    caches on the same key.  A cached order that turns out not to work is
    harmless: it is only a starting point, and the loop carries on from
    there.

    A pinned placement brings its own order, so a clean checkout builds the
    committed board without a cache to help it."""
    if "ROUTE_SEED" not in os.environ and _ROUTE_PIN.get("order"):
        return [n for n in _ROUTE_PIN["order"] if n in netdoc["nets"]]
    if os.environ.get("NO_PLACE_CACHE"):
        return []
    try:
        with open(_order_cache_file()) as f:
            names = json.load(f)
    except (OSError, ValueError):
        return []
    # Nets that no longer exist mean the netlist moved on; drop them rather
    # than letting route_order() raise on a stale name.
    return [n for n in names if n in netdoc["nets"]]


def save_route_order(order):
    if os.environ.get("NO_PLACE_CACHE"):
        return
    try:
        os.makedirs(PLACE_CACHE, exist_ok=True)
        with open(_order_cache_file(), "w") as f:
            json.dump(order, f)
    except OSError:
        pass


def _crowding_nets(missed):
    """Which nets are sitting on top of a ground pad the plane cannot
    reach.  A pour miss names no net of its own - GND is not routed - so
    without this the loop has nothing to promote and stops on the first
    attempt that routes every signal net but strands a ground pin."""
    out = []
    r = int(math.ceil((VIA_PAD / 2 + CLEAR) / GRID))
    by_id = {v: k for k, v in NETID.items()}
    for name in missed:
        ref, _, num = name.rpartition(".")
        p = next((q for q in pads if q["ref"] == ref and q["num"] == num), None)
        if p is None:
            continue
        cx, cy = int(p["x"] / GRID), int(p["y"] / GRID)
        for L in ROUTE_L:
            sub = occ[L][max(0, cy - r):cy + r + 1, max(0, cx - r):cx + r + 1]
            for v in np.unique(sub):
                n = by_id.get(int(v))
                if n and n not in PLANE_NETS and n not in out:
                    out.append(n)
    return out


def route_with_ripup():
    """Route the board up to RIPUP_ROUNDS + 1 times, promoting whatever
    failed, and keep the best attempt.

    Each round extends the BEST order found so far, not the last one
    tried.  Extending the last one turns the search into a random walk:
    the first version did that, reached 0 unrouted and 0 split on attempt
    3, and then spent attempts 4, 5 and 6 wandering away from it with a
    priority list that had grown to fifteen nets and no longer meant
    anything.  Hill-climbing from the best keeps every round a variation
    on something that worked."""
    best_score, best = None, None
    tried_crowding = False
    tried_orders = set()
    best_priority = load_route_order()
    ROUTE_PRIORITY[:] = best_priority
    if RIPUP_LOG and best_priority:
        print("  route order: starting from the cached one (%d nets)"
              % len(best_priority), flush=True)
    for attempt in range(RIPUP_ROUNDS + 1):
        reset_routing()
        fails = route_pass()
        # Score with the CHECKER's measure, not the router's.  A net the
        # router calls finished can still be in two pieces by exact
        # geometry - it thinks in 0.25-unit cells - and a loop that stops
        # when the router is happy stops one problem short.
        build_features()
        split = split_nets()
        _ok, missed, _seen = pour_connectivity()
        score = len(fails) + len(split) + len(missed)
        if RIPUP_LOG:
            print("  route attempt %d: %d unrouted, %d split, %d pads off "
                  "the plane%s" % (attempt, len(fails), len(split), len(missed),
                                   (" (promoted: %s)" % ", ".join(ROUTE_PRIORITY))
                                   if ROUTE_PRIORITY else ""), flush=True)
        if best_score is None or score < best_score:
            best_score = score
            best_priority = list(ROUTE_PRIORITY)
            best = (list(ROUTED), list(VIAS), list(fails),
                    OCC.copy(), CONTESTED.copy())
        if score == 0:
            break
        # What this attempt could not finish, newest first: each of these
        # has just proved it cannot win its channel from where it sat.
        promote = list(dict.fromkeys(
            [f.split(":")[0] for f in fails] + list(split)))
        if not promote:
            # Nothing is unrouted or split; the only complaint left is that
            # the plane cannot reach a pad.  Rerouting the nets crowding it
            # is worth ONE speculative try - the pour does shift with the
            # route - but no more than that: measured, every such round
            # after the first traded a board at 0 unrouted / 0 split for
            # one at 4 unrouted / 4 split.  A pad sealed in a pocket is a
            # placement problem, and the router cannot fix it by trying
            # harder.
            if tried_crowding:
                break
            tried_crowding = True
            promote = _crowding_nets(missed)
        # Never promote a supply rail.  They are already first by
        # route_order()'s own tiering, so "promoting" one only reorders it
        # against the other rails while shoving every learned signal net
        # down the list - measured: an attempt sitting at 0 unrouted, 0
        # split went to 7 unrouted, 8 split the round after -15V was
        # promoted off the back of a pour miss.
        promote = [n for n in promote
                   if n not in best_priority and n not in ("GND", "+15V", "-15V")]
        if not promote:
            break                     # nothing new to learn; stop burning time
        order = promote + best_priority
        # Stop if this order has already been tried.  Promoting the current
        # attempt's failures on top of an unchanged best is a map from an
        # order to the next one, and maps have cycles: with the best stuck
        # at attempt 0, order A failed nets that produced order B, whose
        # failures produced A again, and attempts 3-6 were two orders
        # alternating.  Four full routes for nothing.
        if tuple(order) in tried_orders:
            if RIPUP_LOG:
                print("  route order repeated - the promotion rule has "
                      "cycled, stopping", flush=True)
            break
        tried_orders.add(tuple(order))
        ROUTE_PRIORITY[:] = order
    ROUTED[:], VIAS[:], fails, occ_b, con_b = best
    OCC[:] = occ_b
    CONTESTED[:] = con_b

    # The LAST word on ground, after the last thing that can break it.
    #
    # plane_stubs() runs inside each attempt, but the rip-up loop then
    # throws that attempt away and keeps a different one, and the stitching
    # vias go down afterwards - so the ground check that mattered was run
    # against a board that no longer exists.  It showed: ~20 plane vias
    # were placed over a run and 6 survived into the artifact, and the two
    # pads that failed had had a via on them in an earlier round.
    #
    # So ask the question once more here, against the copper that is
    # actually going to be manufactured, and answer it the way a person
    # would - a via on the pad, straight down to the plane.  pad_plane_via
    # checks exact geometry, so it does not care how congested the
    # ROUTER thinks that neighbourhood is.
    _gnid = NETID["GND"]
    for _ in range(8):
        _ok, _missed, _ = pour_connectivity()
        if _ok:
            break
        _fixed = 0
        for _name in _missed:
            _ref, _, _num = _name.rpartition(".")
            _p = next((q for q in pads
                       if q["ref"] == _ref and q["num"] == _num), None)
            if _p is not None and pad_plane_via(_p, _gnid):
                _fixed += 1
        if not _fixed:
            break

    save_route_order(best_priority)
    return fails


# --------------------------------------------------------------------------
#  is the board actually using its width?
# --------------------------------------------------------------------------
# The panel row fixes the width at six controls x PANEL_PITCH whatever the
# router does, so that width is FREE - `place.terms` only charges for width
# past `wfloor`.  Height is not free, and height is what is left to
# optimise.  A layout that leaves a column empty is therefore taller than it
# needs to be, and nothing in the board line says so.
#
# The reason it happens is worth stating, because it is a property of the
# cost model rather than of any one seed: height is a BOUNDING BOX, so only
# the topmost and bottommost parts get any credit for moving, while every
# other part sees pure wirelength cost for spreading sideways.  There is no
# gradient towards an empty column.
#
# `WIDTH_LOG=1` prints the pads-per-column histogram and its coefficient of
# variation.  Read the HISTOGRAM, not the cv: the cv is normalised on the
# occupied extent, so it answers "are the parts evenly spread" rather than
# "is the board short", and those come apart.  Raising W_H from 60 to 400
# took the board from 114.3 x 102.9 to 114.3 x 77.5 mm and utilisation from
# 51% to 60% while the cv got WORSE, 0.464 to 0.606 - the mass moved right
# (the two right-hand columns went from 26 pads to 43) and the left thinned
# out, which is a shorter board and a less even one.  Height and
# utilisation are the objective; this is a diagnostic for where the parts
# went.
def row_report():
    """Anything sticking out past either pinned edge row, and by how much.

    The rows define the two planes the board edges sit behind, so a part
    outside one is board area that exists only to cover it - and it is
    invisible in the board line, which only reports the total.  This is the
    check that catches it by name."""
    front = max(PLACED_BOX[r][3] for r in PANEL if r in PLACED_BOX)
    back = min(PLACED_BOX[r][1] for r in REAR if r in PLACED_BOX)
    out = []
    for ref, (bx0, by0, bx1, by1) in sorted(PLACED_BOX.items()):
        if ref in PANEL or ref in REAR:
            continue
        if by1 > front:
            out.append("%s %.1f mm past the panel row" % (ref, (by1 - front) * 0.254))
        if by0 < back:
            out.append("%s %.1f mm past the rear row" % (ref, (back - by0) * 0.254))
    print("  rows: %s" % ("; ".join(out) if out else
                          "nothing outside the panel or rear row"))


def width_report(ncol=10):
    xs = [p["x"] for p in pads]
    if not xs:
        return
    x0, x1 = min(xs), max(xs)
    wcol = (x1 - x0) / ncol or 1.0
    counts = [0] * ncol
    for p in pads:
        counts[min(ncol - 1, int((p["x"] - x0) / wcol))] += 1
    mean = sum(counts) / float(ncol)
    cv = (sum((c - mean) ** 2 for c in counts) / ncol) ** 0.5 / mean

    # Occupancy, measured on the PLACEMENT alone - part courtyards against
    # board area - plus the largest rectangle with no part in it.  This is
    # the number that answers "is there a big empty patch", which is what
    # the layout is actually being judged on; verify() reports the same two
    # figures at the end of a full run, counting copper as well.
    area = sum((bx1 - bx0) * (by1 - by0) for bx0, by0, bx1, by1 in placed)
    CELL = 5.0
    gx, gy = int(BW / CELL), int(BH / CELL)
    used = np.zeros((gy, gx), dtype=bool)
    for bx0, by0, bx1, by1 in placed:
        used[max(0, int(by0 / CELL)):min(gy, int(by1 / CELL) + 1),
             max(0, int(bx0 / CELL)):min(gx, int(bx1 / CELL) + 1)] = True
    best = 0
    heights = np.zeros(gx, dtype=int)
    for r in range(gy):
        heights = np.where(used[r], 0, heights + 1)
        stack = []
        for col in range(gx + 1):
            h = heights[col] if col < gx else 0
            start = col
            while stack and stack[-1][1] >= h:
                sc, sh = stack.pop()
                if sh * (col - sc) > best:
                    best = sh * (col - sc)
                    bestwh = (col - sc, sh)
                start = sc
            stack.append((start, h))
    ew, eh = (bestwh if best else (0, 0))
    print("WIDTH cv=%.3f counts=%s util=%.0f%% empty=%.0fx%.0fmm"
          % (cv, ",".join(str(c) for c in counts),
             100.0 * area / (BW * BH),
             ew * CELL * 0.254, eh * CELL * 0.254))


if os.environ.get("WIDTH_LOG"):
    row_report()
    width_report()


# --------------------------------------------------------------------------
#  the structural pre-filter
# --------------------------------------------------------------------------
# A ground pad the plane cannot reach BEFORE any signal net is routed can
# never be reached after one.  Signal traces are foreign copper: they only
# ever take room away from the pour, and the second plane_stubs() pass runs
# on a board with strictly more of them.  So this verdict is final, and it
# costs one stub pass (~seconds) instead of seven full routes (~minutes).
#
# That matters because it is the failure mode a SEARCH spends most of its
# time on.  Every rejected candidate in this project's history failed on
# `the ground pour does not reach N pad(s)` and nothing else, and each one
# was paid for at full price: rip-up dutifully re-routed the whole board six
# more times, learned a route order for it, and arrived at the same pocket
# it started with - a pocket made by the PLACER, which no route order can
# open.  find_board.py now rejects those in seconds.
#
# Off by default in production, where the point is to build the board and
# the full verify has to run regardless; on by default under SWEEP=1, where
# the point is a verdict.
PLANE_PREFILTER = (os.environ.get("PLANE_PREFILTER",
                                  "1" if os.environ.get("SWEEP") else "0")
                   != "0")

if PLANE_PREFILTER:
    plane_stubs()
    _pok, _pmissed, _ = pour_connectivity()
    reset_routing()
    if not _pok:
        print("board %.1f x %.1f mm | %d footprints | %d pads | %d tracks | "
              "%d vias" % (BW * 0.254, BH * 0.254, len(FP_SPANS), len(pads),
                           0, 0))
        print("  - the ground pour does not reach %d pad(s): %s"
              % (len(_pmissed), ", ".join(sorted(_pmissed))))
        print("  (rejected before routing - see PLANE_PREFILTER)")
        print("DRC PROBLEMS (%d)" % len(_pmissed))
        raise SystemExit(0)
    if os.environ.get("PLANE_PREFILTER_ONLY"):
        # Screening mode: say the placement is worth routing and stop.  A
        # search wants this verdict on every seed before it spends minutes
        # on any of them.
        print("board %.1f x %.1f mm | %d footprints | %d pads | 0 tracks | "
              "0 vias" % (BW * 0.254, BH * 0.254, len(FP_SPANS), len(pads)))
        print("PREFILTER OK")
        raise SystemExit(0)

# --------------------------------------------------------------------------
#  the pinned routing
# --------------------------------------------------------------------------
# tools/neaten_routes.py lays the traces for looks and saves them.  They are
# an input here, like placement.json, and only for the board they were made
# for: anything that moves a pad, a net or a label changes the key and sends
# this back to the router above.  verify() does not care which it was.
ROUTES = os.environ.get("ROUTES", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "routes.json"))


def _routes_key():
    what = [[p["ref"], p["num"], p["net"], p["layer"]]
            + [round(p[k], 3) for k in ("x", "y", "w", "h")] for p in pads]
    text = [[round(v, 2) for v in b[:4]]
            for b in [text_bbox(sh) for sh in shapes] + ART_KEEP if b]
    rest = [round(v, 3) for v in (BW, BH, CLEAR, SIG_W, PWR_W, VIA_PAD,
                                  VIA_DRILL)]
    return hashlib.sha256(json.dumps(
        [sorted(what, key=str), sorted(text), rest]).encode()).hexdigest()[:16]


def pinned_routes():
    if not _PIN or not os.path.exists(ROUTES):
        return False
    doc = json.load(open(ROUTES))
    if doc["key"] != _routes_key():
        REPORT.append("tools/routes.json is for another version of this board;"
                      " routed afresh - run tools/neaten_routes.py")
        return False
    reset_routing()
    ROUTED[:] = [(layer, [tuple(p) for p in pts], name)
                 for layer, name, pts in doc["routes"]]
    VIAS[:] = [tuple(v) for v in doc["vias"]]
    return True


if os.environ.get("ROUTE_NONE"):       # neaten_routes.py wants only the parts
    raise SystemExit(0)
PINNED_ROUTES = pinned_routes()
if not PINNED_ROUTES and __name__ == "__main__":
    # The shortest-path router can take many minutes at the committed widths:
    # traces this fat need laying by neaten_routes.py.  Its board is only a
    # draft, so it is drawn at the widths it was built for.
    if not {"SIG_W", "PWR_W"} & set(os.environ):
        os.environ.update(SIG_W="1.2", PWR_W="1.6")
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)
    REPORT.append("a draft, with traces %.0f/%.0f mil wide - run"
                  " tools/neaten_routes.py for the real ones"
                  % (SIG_W * 10, PWR_W * 10))
FAILED = [] if PINNED_ROUTES else route_with_ripup()

# ==========================================================================
#  independent verification - exact geometry, not the router's own bookkeeping
# ==========================================================================
# (d_pt_seg / d_seg_seg / d_pt_rect / d_seg_rect / d_rect_rect / gap moved
# above the routing section - the relaxed retry pass needs them too, to
# check a candidate path for real before committing it, not just hope a
# relaxed pass is safe because it usually is)
# ==========================================================================
#  cut the corners
# ==========================================================================
def raw_corners(pts):
    """Undo chamfer(): the right-angled path the router found."""
    out, i = [pts[0]], 1
    while i < len(pts) - 1:
        if i + 2 < len(pts) + 0:
            (ax, ay), (bx, by) = pts[i], pts[i + 1]
            (px, py), (qx, qy) = pts[i - 1], pts[i + 2]
            short = math.dist(pts[i], pts[i + 1]) <= CHAMFER * 1.415
            if short and ax != bx and ay != by:
                if abs(py - ay) < 1e-9 and abs(qx - bx) < 1e-9:
                    out.append((bx, ay))
                    i += 2
                    continue
                if abs(px - ax) < 1e-9 and abs(qy - by) < 1e-9:
                    out.append((ax, by))
                    i += 2
                    continue
        out.append(pts[i])
        i += 1
    out.append(pts[-1])
    # A corner cut from both sides at once leaves repeats behind.
    return [p for k, p in enumerate(out)
            if k == 0 or math.dist(p, out[k - 1]) > 1e-9]


def cut_corners(raw, cut):
    """`raw` with bend i cut off by a straight piece that starts cut[i]
    before it and ends cut[i] after: 45 degrees, for a square corner."""
    out = [raw[0]]
    for i in range(1, len(raw) - 1):
        if cut[i] <= 0:
            out.append(raw[i])
            continue
        for p in (raw[i - 1], raw[i + 1]):
            k = cut[i] / math.dist(raw[i], p)
            out.append((raw[i][0] + k * (p[0] - raw[i][0]),
                        raw[i][1] + k * (p[1] - raw[i][1])))
    out.append(raw[-1])
    # Two cuts that share a whole run between them meet at a point.
    return [p for k, p in enumerate(out)
            if k == 0 or math.dist(p, out[k - 1]) > 1e-6]


def bend(raw, i):
    """How far the path turns at point i, in radians."""
    (ax, ay), (bx, by), (cx, cy) = raw[i - 1], raw[i], raw[i + 1]
    ux, uy, vx, vy = bx - ax, by - ay, cx - bx, cy - by
    return abs(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))


def octilinear(a, b):
    """Ways to join two points with level, upright and 45-degree runs."""
    (ax, ay), (bx, by) = a, b
    dx, dy = bx - ax, by - ay
    d = min(abs(dx), abs(dy))
    if d < 1e-9 or abs(abs(dx) - abs(dy)) < 1e-9:
        return [[a, b]]
    sx, sy = math.copysign(d, dx), math.copysign(d, dy)
    rx, ry = (dx - sx) / 2, (dy - sy) / 2
    return [[a, (bx - sx, by - sy), b], [a, (ax + sx, ay + sy), b],
            [a, (ax + rx, ay + ry), (bx - rx, by - ry), b]]


# How far back from a square corner the cut starts, most wanted first.  One
# size everywhere looks best; the rest are for corners without room for it.
CUTS = (5.0, 4.0, 3.0, 2.0, 1.5, 1.0)


def tidy_traces():
    """Straighten every trace, then cut its square corners to 45 degrees.

    The router works on a 0.25-unit grid one cell at a time, so its
    diagonals are staircases and a long run may carry a dozen tiny jogs.
    Each trace is redrawn with the fewest level, upright and 45-degree runs
    that fit, and every square corner left gets the largest cut its
    neighbours leave room for.

    It may never cost anything: a change is kept only if it clears every
    other net by CLEAR, clears the labels, and still touches all the copper
    of its own net that the old path touched.  verify() then checks the
    finished shapes from scratch."""
    solid = []
    for p in pads:
        solid.append(dict(k="rect", hw=0.0, net=p["net"],
                          L=(set(ALL_COPPER) if p["layer"] == MULTI
                             else {p["layer"]}),
                          g=(p["x"] - p["w"] / 2, p["y"] - p["h"] / 2,
                             p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)))
    for x, y, name in VIAS:
        solid.append(dict(k="pt", hw=VIA_PAD / 2, L=set(ALL_COPPER),
                          g=(x, y), net=name))
    for hx, hy in MOUNT_HOLES:
        solid.append(dict(k="pt", hw=MOUNT_R, L=set(ALL_COPPER),
                          g=(hx, hy), net="#hole"))
    for b in [text_bbox(sh) for sh in shapes] + ART_KEEP:
        if b is not None:
            solid.append(dict(k="rect", hw=0.0, L={TOP}, g=b[:4],
                              net="#print"))

    def segs(layer, pts, name):
        return [dict(k="seg", hw=net_width(name) / 2, L={layer}, g=(a, b),
                     net=name) for a, b in zip(pts, pts[1:])]

    lines = [segs(*r) for r in ROUTED]
    before = after = square = 0
    for n, (layer, pts, name) in enumerate(ROUTED):
        raw = pts if PINNED_ROUTES else raw_corners(pts)
        if len(raw) < 3:
            continue
        others = [f for f in solid if layer in f["L"]]
        for m, more in enumerate(lines):
            if m != n and ROUTED[m][0] == layer:
                others += more
        x0, x1 = min(p[0] for p in raw) - 4, max(p[0] for p in raw) + 4
        y0, y1 = min(p[1] for p in raw) - 4, max(p[1] for p in raw) + 4
        near = []
        for f in others:
            b, hw = _feature_bbox(f), f["hw"]
            b = (b[0] - hw, b[1] - hw, b[2] + hw, b[3] + hw)
            if b[0] < x1 and b[2] > x0 and b[1] < y1 and b[3] > y0:
                near.append((f, b))
        now = segs(layer, pts, name)
        mine = [(f, max(-0.4, d) + 1e-9) for f, d in
                ((f, min(gap(s, f) for s in now)) for f, _b in near
                 if f["net"] == name) if d <= 1e-9]
        theirs = [(f, b) for f, b in near if f["net"] != name]
        reach = net_width(name) / 2 + CLEAR

        def clears(new):
            for s in segs(layer, new, name):
                (ax, ay), (bx, by) = s["g"]
                lo_x, hi_x = min(ax, bx) - reach, max(ax, bx) + reach
                lo_y, hi_y = min(ay, by) - reach, max(ay, by) + reach
                for f, b in theirs:
                    if (b[0] < hi_x and b[2] > lo_x and b[1] < hi_y
                            and b[3] > lo_y):
                        need = 0.05 if f["net"] == "#print" else CLEAR + 1e-6
                        if gap(s, f) < need:
                            return False
            return True

        def joined(new):
            new = segs(layer, new, name)
            return all(min(gap(s, f) for s in new) <= d for f, d in mine)

        # -- straighten: from each point, jump as far ahead as will fit
        def shortcut(points):
            i, out = 0, [points[0]]
            while i < len(points) - 1:
                for j in range(len(points) - 1, i + 1, -1):
                    way = next((w for w in octilinear(points[i], points[j])
                                if clears(w) and joined(
                                    out[:-1] + w + points[j + 1:])), None)
                    if way:
                        break
                else:
                    j, way = i + 1, points[i:i + 2]
                out += way[1:]
                i = j
            return [p for k, p in enumerate(out)
                    if k in (0, len(out) - 1) or bend(out, k) > 1e-6]

        best = [p for k, p in enumerate(raw)
                if k in (0, len(raw) - 1) or bend(raw, k) > 1e-6]
        for _pass in range(0 if PINNED_ROUTES else 3):
            new = shortcut(best)
            if len(new) >= len(best):
                break
            best = new
        if not (clears(best) and joined(best)):
            continue
        before += len(raw) - 2
        after += len(best) - 2

        # -- cut
        cut = [0.0] * len(best)
        used = 0.0                    # of the run arriving at this bend
        for i in range(1, len(best) - 1):
            ahead = math.dist(best[i], best[i + 1])
            room = min(math.dist(best[i - 1], best[i]) - used,
                       ahead / (1 if i == len(best) - 2 else 2))
            used = 0.0
            if bend(best, i) < 1.5:   # a 45-degree bend is as wanted
                continue
            for c in CUTS:
                if c > room:
                    continue
                cut[i] = c
                part = cut_corners(best[i - 1:i + 2], [0, c, 0])
                if clears(part) and joined(cut_corners(best, cut)):
                    used = c
                    break
                cut[i] = 0.0
            else:
                square += 1
        ROUTED[n] = (layer, cut_corners(best, cut), name)
        lines[n] = segs(*ROUTED[n])
    REPORT.append("traces straightened from %d bends to %d; %d square corners"
                  " had no room for a 45-degree cut" % (before, after, square))


if os.environ.get("TIDY", "1") != "0":
    tidy_traces()
build_features()


def verify():
    problems = []
    # -- nothing but the ground pour may show through the bare-copper lines
    for layer, pts, name in ROUTED:
        for box in ART_KEEP:
            if layer == TOP and name != "GND" and any(
                    d_seg_rect(a, b, box) < net_width(name) / 2
                    for a, b in zip(pts, pts[1:])):
                problems.append("%s runs under the gold artwork" % name)
                break
    for x, y, name in VIAS:
        if any(d_pt_rect(x, y, box) < VIA_PAD / 2 for box in ART_KEEP):
            problems.append("a via (%s) sits in the gold artwork" % name)
    # -- printed lines must not cross a pad: the fab would cut them there
    for sh in shapes[ART_FROM:ART_TO]:
        f = sh.split("~")
        if f[0] != "TRACK" or f[2] != str(TOPSILK):
            continue
        cs = [float(v) for v in f[4].split()]
        line = list(zip(cs[0::2], cs[1::2]))
        for pd in pads:
            box = (pd["x"] - pd["w"] / 2, pd["y"] - pd["h"] / 2,
                   pd["x"] + pd["w"] / 2, pd["y"] + pd["h"] / 2)
            if any(d_seg_rect(a, b, box) < float(f[1]) / 2
                   for a, b in zip(line, line[1:])):
                problems.append("artwork crosses pad %s.%s"
                                % (pd["ref"], pd["num"]))
    # -- clearance: every pair of features on a shared layer, different nets
    for i, j in _clearance_pairs():
        f, g = FEATURES[i], FEATURES[j]
        d = gap(f, g)
        problems.append("clearance %.2f mil between %s (%s) and %s (%s)"
                        % (d * 10, f["tag"], f["net"],
                           g["tag"], g["net"]))
    # -- connectivity: union-find over touching same-net features.  Shared
    # with the rip-up loop, which has to score attempts by exactly this.
    # Plane nets are exempt - proven by the pour check below, not by traces.
    for name, groups in sorted(split_nets().items()):
        problems.append("net %s is in %d pieces: %s"
                        % (name, len(groups), groups))
    # -- nothing may sit under a mounting hole
    for hx, hy in MOUNT_HOLES + [(a, b) for a, b in POT_BOSSES]:
        for f in FEATURES:
            if f["k"] == "rect":
                d = d_pt_rect(hx, hy, f["g"])
            elif f["k"] == "seg":
                d = d_pt_seg(hx, hy, f["g"][0][0], f["g"][0][1],
                             f["g"][1][0], f["g"][1][1])
            else:
                d = math.dist((hx, hy), f["g"])
            r = MOUNT_R if (hx, hy) in MOUNT_HOLES else BOSS_R
            if d - f["hw"] < r + CLEAR:
                problems.append("%s (%s) is %.1f mil from the hole at "
                                "%g,%g" % (f["tag"], f["net"], (d - f["hw"]) * 10,
                                           hx, hy))
    # -- every component inboard of every mounting screw, horizontally.
    #    EDGE_X is supposed to make this true by construction; checking it
    #    is how a future change to EDGE_X, MOUNT_X or the panel row finds
    #    out it broke the guarantee, rather than a knob on an unsupported
    #    corner finding out for it.
    if MOUNT_HOLES:
        _hx0 = min(h[0] for h in MOUNT_HOLES)
        _hx1 = max(h[0] for h in MOUNT_HOLES)
        for _ref, _b in sorted(PLACED_BOX.items()):
            if _b[0] < _hx0 or _b[2] > _hx1:
                problems.append(
                    "%s reaches x %.1f-%.1f mm, outside the mounting holes "
                    "at %.1f and %.1f mm - that corner is unsupported"
                    % (_ref, _b[0] * 0.254, _b[2] * 0.254,
                       _hx0 * 0.254, _hx1 * 0.254))
    # -- everything inside the board
    for p in pads:
        if not (2 < p["x"] < BW - 2 and 2 < p["y"] < BH - 2):
            problems.append("pad %s.%s outside board" % (p["ref"], p["num"]))
    # -- board utilisation and the largest wasted rectangle.  This is the
    #    "why is there a big empty patch" check, done arithmetically instead
    #    of by squinting at the preview.
    CELL = 5.0
    nx, ny = int(BW / CELL), int(BH / CELL)
    used = np.zeros((ny, nx), dtype=bool)

    def mark(x0, y0, x1, y1):
        used[max(0, int(y0 / CELL)):min(ny, int(y1 / CELL) + 1),
             max(0, int(x0 / CELL)):min(nx, int(x1 / CELL) + 1)] = True

    for b_ in placed:
        mark(*b_)
    for f in FEATURES:
        if f["k"] == "rect":
            mark(*f["g"])
        elif f["k"] == "seg":
            (ax, ay), (bx, by) = f["g"]
            mark(min(ax, bx) - 1, min(ay, by) - 1, max(ax, bx) + 1, max(ay, by) + 1)
        else:
            mark(f["g"][0] - 2, f["g"][1] - 2, f["g"][0] + 2, f["g"][1] + 2)
    for hx, hy in MOUNT_HOLES:
        mark(hx - MOUNT_R, hy - MOUNT_R, hx + MOUNT_R, hy + MOUNT_R)

    # largest all-empty axis-aligned rectangle, by the standard histogram method
    best = (0, 0, 0, 0, 0)
    heights = np.zeros(nx, dtype=int)
    for r in range(ny):
        heights = np.where(used[r], 0, heights + 1)
        stack = []
        for c in range(nx + 1):
            h = heights[c] if c < nx else 0
            start = c
            while stack and stack[-1][1] >= h:
                sc, sh = stack.pop()
                area = sh * (c - sc)
                if area > best[0]:
                    best = (area, sc, r - sh + 1, c, r + 1)
                start = sc
            stack.append((start, h))
    fill = 100.0 * used.sum() / used.size
    wa, wx0, wy0, wx1, wy1 = best
    REPORT.append("board utilisation %.0f%%; largest empty rectangle "
                  "%.0f x %.0f mm at (%.0f, %.0f)"
                  % (fill, (wx1 - wx0) * CELL * 0.254, (wy1 - wy0) * CELL * 0.254,
                     wx0 * CELL * 0.254, wy0 * CELL * 0.254))
    if wa * CELL * CELL > 0.10 * BW * BH:
        problems.append("a single empty rectangle is %.0f%% of the board "
                        "(%.0f x %.0f mm at %.0f,%.0f) - the board can probably "
                        "be smaller or the parts spread better"
                        % (100.0 * wa * CELL * CELL / (BW * BH),
                           (wx1 - wx0) * CELL * 0.254, (wy1 - wy0) * CELL * 0.254,
                           wx0 * CELL * 0.254, wy0 * CELL * 0.254))

    # -- silkscreen: not over exposed pads, not over top-layer copper (traces
    #    or vias - bottom copper is on the other side of the board, so it
    #    can't visually clash with top silk), not off the board.  Covers
    #    plain labels (TEXT~L) and designators (TEXT~P) alike.  This is now a
    #    belt-and-braces check: top-layer copper is kept out from under silk
    #    at routing time (see the SILK_NET keepout, above), so a hit here
    #    means that keepout was bypassed somehow, not the first line of
    #    defence against it.
    silks = [b for b in (text_bbox(sh) for sh in shapes) if b is not None]
    _silk_hits = _silk_over_copper(silks)
    for si, (sx0, sy0, sx1, sy1, txt) in enumerate(silks):
        if sx0 < 1 or sy0 < 1 or sx1 > BW - 1 or sy1 > BH - 1:
            problems.append("silk '%s' runs off the board edge" % txt)
        for pd in pads:
            if (sx0 < pd["x"] + pd["w"] / 2 and pd["x"] - pd["w"] / 2 < sx1 and
                    sy0 < pd["y"] + pd["h"] / 2 and pd["y"] - pd["h"] / 2 < sy1):
                problems.append("silk '%s' sits over pad %s.%s"
                                % (txt, pd["ref"], pd["num"]))
                break
        why = _silk_hits.get(si)
        if why:
            problems.append(why)

    # -- copper must not crowd the board edge
    for f in FEATURES:
        g = f["g"]
        xs = ([g[0], g[2]] if f["k"] == "rect" else
              [g[0][0], g[1][0]] if f["k"] == "seg" else [g[0]])
        ys = ([g[1], g[3]] if f["k"] == "rect" else
              [g[0][1], g[1][1]] if f["k"] == "seg" else [g[1]])
        if (min(xs) - f["hw"] < 2 or min(ys) - f["hw"] < 2 or
                max(xs) + f["hw"] > BW - 2 or max(ys) + f["hw"] > BH - 2):
            problems.append("%s (%s) is within 0.5 mm of the board edge"
                            % (f["tag"], f["net"]))
            break

    # -- schematic agreement
    sch = {tuple(m.rpartition(".")[::2]) for mem in netdoc["nets"].values() for m in mem}
    have = {(p["ref"], p["num"]) for p in pads}
    if sch - have:
        problems.append("schematic pins with no pad: %s" % sorted(sch - have))
    if have - sch:
        problems.append("pads with no schematic pin: %s" % sorted(have - sch))

    # -- footprint courtyards must not overlap.  Nothing upstream of this
    #    actually checks that two DIFFERENT components' bodies stay apart -
    #    copper clearance only catches it if their pads happen to collide too.
    #    A rotation or slot change that looks fine electrically can still put
    #    two parts on top of each other visually/mechanically without this.
    for i, a in enumerate(placed):
        for b in placed[i + 1:]:
            if boxes_overlap(a, b):
                problems.append("footprint courtyards overlap: %s / %s"
                                % (tuple(round(v, 1) for v in a),
                                   tuple(round(v, 1) for v in b)))
    return problems


ISSUES = verify()
_pour_ok, _pour_missed, _ = pour_connectivity()
if not _pour_ok:
    ISSUES.append("the ground pour does not reach %d pad(s): %s"
                  % (len(_pour_missed), _pour_missed[:8]))

# SWEEP=1: report the verdict and stop, skipping every artifact write
# (EasyEDA JSON, SVG, the cairosvg PNG render, BOM and CPL).  A board-size
# search only ever reads these three lines, and the files it would write
# are for a size that is about to be thrown away - worse, each sweep run
# would overwrite the real board's committed output files with a candidate
# that may not even verify.
def copper_report():
    """How much wire the board spends.  tools/refine_board.py optimises it."""
    mm = sum(math.dist(a, b) for _l, pts, net in ROUTED if net != "GND"
             for a, b in zip(pts, pts[1:])) * 0.254
    return "routing: %.0f mm of signal copper" % mm


if os.environ.get("SWEEP"):
    print("board %.1f x %.1f mm | %d footprints | %d pads | %d tracks | %d vias"
          % (BW * 0.254, BH * 0.254, len(FP_SPANS), len(pads), len(ROUTED), len(VIAS)))
    print(copper_report())
    print("order: %s" % json.dumps(list(ROUTE_PRIORITY)))
    # Utilisation and the largest empty rectangle, same as the full path.
    # A sweep that is measuring how densely a placement packs the board
    # could not see either of them, which is exactly the number the W_FILL
    # experiment needed.
    for _r in REPORT:
        print("  note:", _r)
    for _p in FAILED:
        print("  UNROUTED", _p)
    for _p in ISSUES:
        print("  -", _p)
    # Same verdict line the full path prints.  Sweep mode used to report
    # its problems without ever stating a count, which let a caller that
    # looked for the count conclude there were none - tools/find_board.py
    # reported 24 boards out of 24 as verifying clean when not one of them
    # did.  Both paths now say the same thing the same way.
    print("DRC PROBLEMS (%d)" % (len(ISSUES) + len(FAILED)))
    raise SystemExit(0)


# ==========================================================================
#  emit copper, outline, pour; wrap footprints as EasyEDA components
# ==========================================================================
for layer, pts, name in ROUTED:
    track(pts, layer, net_width(name), name)
for x, y, name in VIAS:
    shapes.append("VIA~%g~%g~%g~%s~%g~%s" % (x, y, VIA_PAD, name, VIA_DRILL / 2, gid()))

for hx, hy in MOUNT_HOLES:
    shapes.append("HOLE~%g~%g~12.6~%s" % (hx, hy, gid()))
for hx, hy in POT_BOSSES:
    shapes.append("HOLE~%g~%g~9.0~%s" % (hx, hy, gid()))
track([(0, 0), (BW, 0), (BW, BH), (0, BH), (0, 0)], OUTLINE, 0.6)

# A GND pour on every copper layer.  On TOP/BOTTOM (and Inner2) it fills
# whatever the signals left; on Inner1 it is the plane, and there is
# nothing else on that layer to fill around.  All four are emitted the
# same way, so "rebuild copper areas on import" covers the plane too - see
# the warning in README.md, which is load-bearing.
for L in GRID_LAYER:
    shapes.append("COPPERAREA~%g~%d~GND~%s~1~solid~%s~spoke~none~[]~0~2~1~none"
                  % (PWR_W, L,
                     " ".join("%g %g" % p for p in
                              [(2, 2), (BW - 2, 2), (BW - 2, BH - 2), (2, BH - 2)]),
                     gid()))


def wrap_footprints(shape_list):
    out, idx = [], 0
    for ref, a, b, x, y in sorted(FP_SPANS, key=lambda t: t[1]):
        out.extend(shape_list[idx:a])
        info = PARTS.get(ref) or PARTS.get(ref + "  MC33079") or {}
        val = info.get("value", "")
        lcsc, pkg, _lib, _stk = LCSC.get(val, ("", info.get("pkg", ""), "", 0))
        attrs = ("package`%s`Contributor`gen_pcb_smd`Value`%s`"
                 % (pkg or info.get("pkg", ""), val))
        if lcsc:
            attrs += "Supplier`LCSC`Supplier Part`%s`" % lcsc
        out.append("LIB~%g~%g~%s~0~~%s~0#@$%s"
                   % (x, y, attrs, gid(), "#@$".join(shape_list[a:b])))
        idx = b
    out.extend(shape_list[idx:])
    return out


FINAL = wrap_footprints(shapes)

doc = {
    "head": {"docType": "3", "editorVersion": "6.5.46", "newgId": True,
             "c_para": {"Prefix Start": "1"}, "hasIdFlag": True,
             "importFlag": 0, "transformList": ""},
    "canvas": "CA~%g~%g~#000000~yes~#FFFFFF~10~%g~%g~line~0.5~mil~0.5~45~visible~0.5~0~0"
              % (BW * 2, BH * 2, BW * 2, BH * 2),
    "shape": FINAL,
    "layers": (["1~TopLayer~#FF0000~true~true~true",
               "2~BottomLayer~#0000FF~true~false~true",
               "3~TopSilkLayer~#FFFF00~true~false~true",
               "4~BottomSilkLayer~#808000~true~false~true",
               "5~TopPasterLayer~#808080~false~false~false",
               "6~BottomPasterLayer~#800000~false~false~false",
               "7~TopSolderLayer~#800080~false~false~false",
               "8~BottomSolderLayer~#AA00FF~false~false~false",
               "9~Ratlines~#6464FF~true~false~true",
               "10~BoardOutline~#FF00FF~true~false~true",
               "11~Multi-Layer~#C0C0C0~true~false~true",
               "12~Document~#FFFFFF~true~false~true"]
              + (["21~Inner1~#008000~true~false~true",
                  "22~Inner2~#00FF00~true~false~true"] if FOURLAYER else [])),
    "objects": ["Component", "Prefix", "Name", "BoardOutLine", "Pad", "Via",
                "Track", "Hole", "Copper", "Text", "Dimension", "Solid"],
    "BBox": {"x": 0, "y": 0, "width": BW, "height": BH},
    "preference": {"hideFootprints": "", "hideNets": ""},
    "DRCRULE": {"trackWidth": SIG_W, "track2Track": CLEAR, "pad2Pad": CLEAR,
                "track2Pad": CLEAR, "hole2Hole": 1.2, "holeSize": VIA_DRILL,
                "Default": {"trackWidth": SIG_W, "clearance": CLEAR,
                            "viaHoleDiameter": VIA_DRILL, "viaDiameter": VIA_PAD}},
    "netColors": {},
}
pcbdir = os.path.join(ROOT, "pcb")
os.makedirs(pcbdir, exist_ok=True)
with open(os.path.join(pcbdir, SLUG + "-pcb.json"), "w") as f:
    json.dump(doc, f, indent=1)

# ---- JLCPCB BOM (origin independent) and CPL (reference only) ------------
bom = {}
for ref, info in PARTS.items():
    if not info["assembled"]:
        continue
    r = ref.split()[0]
    val = info["value"]
    lcsc, pkg, lib, stk = LCSC.get(val, ("", info["pkg"], "?", 0))
    bom.setdefault((val, pkg, lcsc, lib), []).append(r)


def sortkey(r):
    m = re.match(r"([A-Za-z]+)(\d+)([A-Za-z]*)", r)
    return (m.group(1), int(m.group(2)), m.group(3)) if m else (r, 0, "")


lines = ["Comment,Designator,Footprint,LCSC Part #,JLC Library"]
for (val, pkg, lcsc, lib), refs in sorted(bom.items(), key=lambda kv: kv[0][1]):
    refs.sort(key=sortkey)
    lines.append('%s,"%s",%s,%s,%s' % (val, ",".join(refs), pkg, lcsc, lib))
bomdir = os.path.join(ROOT, "bom")
os.makedirs(bomdir, exist_ok=True)
with open(os.path.join(bomdir, "jlcpcb-bom-retuned-quad-smd.csv"), "w") as f:
    f.write("\n".join(lines) + "\n")

# The CPL angle is measured anticlockwise from the orientation the part has
# in JLCPCB's library, which is not the one it is drawn in here.  Both halves
# matter: xf_rot() turns clockwise on screen (y runs down), and each package
# starts from a different place.  The offsets come from comparing our pads
# with LCSC's own footprints for C81598, C9376 and C258195; validate_fab.py
# re-derives every polarised part's angle from the finished copper.  Writing
# info["rot"] straight out had all three op-amps a quarter turn off.
CPL_ZERO = {"SOD-123": 180, "SOIC-14": 270, "SOT-23": 90}
cpl = ["Designator,Mid X,Mid Y,Layer,Rotation"]
for ref, info in sorted(PARTS.items()):
    if not info["assembled"]:
        continue
    cpl.append("%s,%.4fmm,%.4fmm,top,%d"
               % (ref.split()[0], info["x"] * 0.254, (BH - info["y"]) * 0.254,
                  (CPL_ZERO.get(info["pkg"], 0) - info["rot"]) % 360))
with open(os.path.join(bomdir, "jlcpcb-cpl-retuned-quad-smd.csv"), "w") as f:
    f.write("\n".join(cpl) + "\n")


# ---- the parts table, generated -----------------------------------------
# This lived in docs/pcb-notes-smd.md as a hand-written table and rotted
# exactly as you would expect: it still listed two MC33079 after the output
# buffers added a third, C5-C8 after the third package added C9/C10, and one
# 10uF designator after six more appeared - alongside a part number that had
# since gone end-of-life.  It is the same "hand-maintained second copy"
# that this project already refuses to keep for footprint geometry.
#
# So it comes out of the BOM that the fab will actually be sent.  The
# COMMENTARY - why the tuning caps are two 33nF, which extended lines are
# avoidable - stays in pcb-notes-smd.md, where a human writes it.
def _ref_ranges(refs):
    """R1,R2,R3,R7 -> 'R1-R3, R7'; keeps a long designator list readable."""
    out, i = [], 0
    keyed = sorted(refs, key=sortkey)
    while i < len(keyed):
        j = i
        pre, num = re.match(r"([A-Za-z]+)(\d+)", keyed[i]).groups()
        while (j + 1 < len(keyed)
               and re.match(r"([A-Za-z]+)(\d+)$", keyed[j + 1])
               and re.match(r"([A-Za-z]+)(\d+)", keyed[j + 1]).group(1) == pre
               and int(re.match(r"([A-Za-z]+)(\d+)", keyed[j + 1]).group(2))
               == int(re.match(r"([A-Za-z]+)(\d+)", keyed[j]).group(2)) + 1):
            j += 1
        out.append(keyed[i] if j == i else
                   "%s, %s" % (keyed[i], keyed[j]) if j == i + 1 else
                   "%s-%s" % (keyed[i], keyed[j]))
        i = j + 1
    return ", ".join(out)


_hand = sorted((r for r, i in PARTS.items() if not i["assembled"]), key=sortkey)
_pt = ["# Parts",
       "",
       "Generated by `tools/gen_pcb_smd.py` from the BOM the fab is sent, so",
       "it cannot drift from the board. Stock is the figure recorded when each",
       "part was last looked up; `python3 tools/validate_fab.py --online`",
       "queries the live number and **fails** if a part no longer resolves.",
       "",
       "## Machine-assembled (%d of %d footprints)"
       % (sum(len(_r) for _r in bom.values()), len(FP_SPANS)),
       "",
       "| Value | Designators | Package | LCSC | JLC library | Stock at lookup |",
       "|---|---|---|---|---|---|"]
for (_val, _pkg, _lcsc, _lib), _refs in sorted(bom.items(), key=lambda kv: kv[0][1]):
    _stk = LCSC.get(_val, ("", "", "", 0))[3]
    _pt.append("| %s | %s | %s | `%s` | %s | %s |"
               % (_val, _ref_ranges(_refs), _pkg, _lcsc,
                  "**basic**" if _lib == "basic" else _lib,
                  "{:,}".format(_stk).replace(",", " ") if _stk else "-"))
_pt += ["",
        "## Hand-soldered (%d footprints)" % len(_hand),
        "",
        "JLCPCB does not assemble through-hole parts. Every one of these is",
        "edge or panel hardware, so none of it is fiddly.",
        "",
        "| Designator | What it is | Value / package |",
        "|---|---|---|"]
_ROLE = {"J1": "Power input, +15 V / GND / -15 V",
         "J2": "Line input", "J3": "HIGH output", "J4": "MID output",
         "J5": "LOW output", "J6": "Panel-LED header (optional)",
         "TP1": "Test point, HIGH/MID null", "TP2": "Test point, MID/LOW null"}
_ROLE.update({"VR3": "HIGH band volume", "VR4": "MID band volume",
              "VR5": "LOW band volume", "VR6": "Master volume",
              "VR1": "HIGH/MID crossover frequency",
              "VR2": "MID/LOW crossover frequency",
              "SW1": "HIGH mute button", "SW2": "MID mute button",
              "SW3": "LOW mute button"})
for _r in _hand:
    # For a connector or test point the "value" IS the package, so printing
    # both just says it twice.
    _v, _k = PARTS[_r]["value"], PARTS[_r]["pkg"]
    _pt.append("| `%s` | %s | %s |"
               % (_r, _ROLE.get(_r, _r), _k if _v in (_k, _r) else
                  "%s, %s" % (_v, _k)))
_pt += ["",
        "Commentary - why the tuning capacitors are two 33 nF in parallel, and",
        "which extended-library lines are worth avoiding - is in",
        "[`pcb-notes-smd.md`](pcb-notes-smd.md#parts).",
        ""]
with open(os.path.join(ROOT, "docs", "parts.md"), "w") as f:
    f.write("\n".join(_pt))


# ---- front-panel drilling ------------------------------------------------
# The board mounts flat, perpendicular to the front panel, with nine shafts
# and plungers passing through it.  Their spacing is not uniform - knobs sit
# at PANEL_PITCH and buttons at SWITCH_PITCH - and it moves whenever either
# is retuned, so anyone drilling a panel from the PCB preview is measuring
# a picture.  Emit the real numbers instead, from the same placement the
# copper came from.
#
# X only.  How far the shaft axis sits ABOVE the board is a datasheet
# number for the specific pot and button, and this project's pot body is
# checked against a datasheet in plan only - so stating a height here
# would be inventing the one dimension that cannot be checked.  The
# horizontal spacing is the hard part and is exact; the vertical offset is
# one number the builder sets once for the whole row.
_PANEL_ROLE = dict(POT_LABEL)
_PANEL_ROLE.update(SWITCH_LABEL)
_PANEL_ROLE.setdefault("VR1", "HIGH/MID freq")
_PANEL_ROLE.setdefault("VR2", "MID/LOW freq")
_panel_rows = []
for _ref in PANEL_ORDER:
    _info = PARTS.get(_ref) or PARTS.get(_ref + "A")
    if not _info:
        continue
    _is_sw = _ref in SWITCH_LABEL
    _panel_rows.append((_ref, _PANEL_ROLE.get(_ref, _ref),
                        _info["x"] * 0.254,
                        "6 mm shaft" if not _is_sw else "2.8 mm plunger",
                        "7.0" if not _is_sw else "4.0"))
_pd = ["# Front-panel drilling",
       "",
       "Generated by `tools/gen_pcb_smd.py` from the placement that produced",
       "the copper - regenerate the board and this file follows it.",
       "",
       "Board is **%.1f mm wide x %.1f mm deep**, mounted flat and"
       % (BW * 0.254, BH * 0.254),
       "perpendicular to the panel, controls along the front edge.",
       "",
       "All X are measured **from the left-hand edge of the board**, looking",
       "at the front panel from the front, with the board's left edge aligned",
       "to the panel's reference point. Left to right the row reads MASTER,",
       "then LOW -> HIGH, each mute button beside the volume trim it mutes.",
       "",
       "| Designator | Control | X from left edge | Passes through | Suggested hole |",
       "|---|---|---|---|---|"]
for _r, _role, _x, _thru, _dia in _panel_rows:
    _pd.append("| `%s` | %s | **%.1f mm** | %s | %s mm |" % (_r, _role, _x, _thru, _dia))
_pd += ["",
        "Centre-to-centre spacing, in order: " +
        ", ".join("%.1f" % (_panel_rows[_i + 1][2] - _panel_rows[_i][2])
                  for _i in range(len(_panel_rows) - 1)) + " mm.",
        "",
        "Two pitches, deliberately: %.1f mm between two knobs "
        "(`PANEL_PITCH`, a human-factors" % (PANEL_PITCH * 0.254),
        "number - a knob for a 6 mm shaft is 15-20 mm across), and %.1f mm "
        "wherever a" % (SWITCH_PITCH * 0.254),
        "button is one of the pair (`SWITCH_PITCH`) - a 2.8 mm plunger does not",
        "need a knob's worth of panel.",
        "",
        "**The height of each axis above the board is not given here.** It is a",
        "datasheet number for the specific pot and push-switch, and it is not",
        "recorded in this repository. Measure it once from the real parts; it is",
        "the same offset for the whole row.",
        "",
        "## Mounting holes",
        "",
        "%.1f mm diameter (M3 clearance), measured from the same left edge and"
        % (MOUNT_R * 2 * 0.254),
        "from the REAR edge. **X is fixed** at %.2f mm from each side: the board"
        % (MOUNT_X * 0.254),
        "is widened so that strip contains no components, which is what puts",
        "every part inboard of every screw. Y starts %.2f mm in and moves only"
        % (MOUNT_INSET * 0.254),
        "as far as it must to clear the two pinned rows, so the two on one side",
        "may not match the two on the other - use these numbers, not the corners.",
        "",
        "| X from left | Y from rear | Board material outside it |",
        "|---|---|---|"]
for _hx, _hy in sorted(MOUNT_HOLES):
    _pd.append("| %.2f mm | %.2f mm | %.2f mm |"
               % (_hx * 0.254, _hy * 0.254,
                  (min(_hx, BW - _hx, _hy, BH - _hy) - MOUNT_R) * 0.254))
_pd += [""]
with open(os.path.join(ROOT, "docs", "panel-drilling.md"), "w") as f:
    f.write("\n".join(_pd))


# ---- preview -------------------------------------------------------------
# One colour per signal layer, so the preview stops being a lie the moment
# there are more than two of them.  Inner1 is the ground plane and has no
# tracks to draw.
LAYER_COLOUR = {TOP: "#d94b3a", BOT: "#3a6fd9", INNER2: "#5fbf5f"}


def preview():
    sc = 4
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%g" height="%g" '
         'viewBox="-4 -4 %g %g">' % (BW * sc, BH * sc, BW + 8, BH + 8),
         '<rect x="-4" y="-4" width="%g" height="%g" fill="#0b3d2e"/>' % (BW + 8, BH + 8)]
    for layer, pts, name in ROUTED:
        o.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%g" '
                 'stroke-opacity="0.95" stroke-linecap="round" stroke-linejoin="round"/>'
                 % (" ".join("%g,%g" % p for p in pts),
                    LAYER_COLOUR.get(layer, "#3a6fd9"), net_width(name)))
    for pts in GOLD:
        o.append('<polyline points="%s" fill="none" stroke="#e8c069" '
                 'stroke-width="%g"/>'
                 % (" ".join("%g,%g" % p for p in pts), GOLD_W))
    for p in pads:
        o.append('<rect x="%g" y="%g" width="%g" height="%g" fill="#e8c069" rx="0.3"/>'
                 % (p["x"] - p["w"] / 2, p["y"] - p["h"] / 2, p["w"], p["h"]))
        if p["layer"] == MULTI:
            o.append('<circle cx="%g" cy="%g" r="1" fill="#0b3d2e"/>' % (p["x"], p["y"]))
    for x, y, name in VIAS:
        o.append('<circle cx="%g" cy="%g" r="%g" fill="#c9c9c9"/>' % (x, y, VIA_PAD / 2))
        o.append('<circle cx="%g" cy="%g" r="%g" fill="#0b3d2e"/>' % (x, y, VIA_DRILL / 2))
    for s in shapes:
        f = s.split("~")
        if f[0] == "TRACK" and f[2] in ("3", "10"):
            o.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="%s"/>'
                     % (f[4], "#f2f0e6" if f[2] == "3" else "#ff66ff", f[1]))
        elif f[0] == "TEXT":
            o.append('<text x="%s" y="%s" font-family="DejaVu Sans" font-size="%s" '
                     'fill="#f2f0e6">%s</text>' % (f[2], f[3], f[9], f[10]))
        elif f[0] == "HOLE":
            o.append('<circle cx="%s" cy="%s" r="%g" fill="#0b3d2e" stroke="#f2f0e6" '
                     'stroke-width="0.4"/>' % (f[1], f[2], float(f[3]) / 2))
    o.append("</svg>")
    return "\n".join(o)


def preview_finish():
    """The bare board from above as it should look when made: matte black
    mask, white print, gold-plated copper.  Only the top layer shows, and
    under black mask its traces are a faint relief - which is why the
    drawing above stays the one to check wiring with."""
    mask, relief, bare = "#17181b", "#24262b", "#dcae52"
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%g" height="%g" '
         'viewBox="-10 -10 %g %g">' % (BW * 4, BH * 4, BW + 20, BH + 20),
         '<rect x="-10" y="-10" width="%g" height="%g" fill="#d8d9dc"/>'
         % (BW + 20, BH + 20),
         '<rect width="%g" height="%g" fill="%s"/>' % (BW, BH, mask),
         '<rect x="2" y="2" width="%g" height="%g" fill="%s"/>'
         % (BW - 4, BH - 4, relief)]

    def line(pts, colour, w):
        o.append('<polyline points="%s" fill="none" stroke="%s" '
                 'stroke-width="%g" stroke-linecap="round" '
                 'stroke-linejoin="round"/>'
                 % (" ".join("%g,%g" % p for p in pts), colour, w))

    def box(p, grow, colour):
        o.append('<rect x="%g" y="%g" width="%g" height="%g" fill="%s" '
                 'rx="0.4"/>' % (p["x"] - p["w"] / 2 - grow,
                                 p["y"] - p["h"] / 2 - grow,
                                 p["w"] + 2 * grow, p["h"] + 2 * grow, colour))

    def dot(x, y, radius, colour):
        o.append('<circle cx="%g" cy="%g" r="%g" fill="%s"/>'
                 % (x, y, radius, colour))

    # The gap the pour leaves round everything that is not ground, then the
    # copper itself.
    top = [(pts, name) for layer, pts, name in ROUTED if layer == TOP]
    for pts, name in top:
        if name != "GND":
            line(pts, mask, net_width(name) + 2 * POUR_CLEAR)
    for x, y, name in VIAS:
        if name != "GND":
            dot(x, y, VIA_PAD / 2 + POUR_CLEAR, mask)
    for p in pads:
        box(p, POUR_CLEAR, mask)
    for pts, name in top:
        line(pts, relief, net_width(name))
    for x, y, _name in VIAS:
        dot(x, y, VIA_PAD / 2, relief)
        dot(x, y, VIA_DRILL / 2, "#101113")
    for pts in GOLD:
        line(pts, bare, GOLD_W)
    for p in pads:
        box(p, 0, bare)
        if p["layer"] == MULTI:
            dot(p["x"], p["y"], min(p["w"], p["h"]) * 0.28, "#d8d9dc")
    for sh in shapes:
        f = sh.split("~")
        if f[0] == "TRACK" and f[2] == str(TOPSILK):
            cs = [float(v) for v in f[4].split()]
            line(list(zip(cs[0::2], cs[1::2])), "#f4f4f1", float(f[1]))
        elif f[0] == "TEXT":
            o.append('<text x="%s" y="%s" font-family="DejaVu Sans" '
                     'font-size="%s" fill="#f4f4f1">%s</text>'
                     % (f[2], f[3], f[9], f[10]))
        elif f[0] == "HOLE":
            dot(float(f[1]), float(f[2]), float(f[3]) / 2, "#d8d9dc")
    o.append("</svg>")
    return "\n".join(o)


finish = preview_finish()
with open(os.path.join(pcbdir, SLUG + "-finish.svg"), "w") as f:
    f.write(finish)
svg = preview()
with open(os.path.join(pcbdir, SLUG + "-pcb.svg"), "w") as f:
    f.write(svg)
# The PNG is a COMMITTED artifact, so skipping it quietly leaves a stale
# picture of a board that has changed - the run says "verified" and the
# repo shows the previous layout.  Warn loudly and set a flag that makes
# the process exit non-zero, so a regeneration that could not draw the
# preview cannot be mistaken for one that did.
_PNG_OK = True
try:
    import cairosvg
    cairosvg.svg2png(bytestring=svg.encode(),
                     write_to=os.path.join(pcbdir, SLUG + "-pcb.png"),
                     output_width=int(BW * 4), output_height=int(BH * 4))
    cairosvg.svg2png(bytestring=finish.encode(),
                     write_to=os.path.join(pcbdir, SLUG + "-finish.png"),
                     output_width=int(BW * 4), output_height=int(BH * 4))
except Exception as exc:
    _PNG_OK = False
    print("PNG PREVIEW FAILED (%s) - pcb/%s-pcb.png is now STALE and does "
          "not show this board" % (exc, SLUG))

print("board %.1f x %.1f mm | %d footprints | %d pads | %d tracks | %d vias"
      % (BW * 0.254, BH * 0.254, len(FP_SPANS), len(pads), len(ROUTED), len(VIAS)))
print(copper_report())
if not _PIN:
    print("placement: %d restarts, net half-perimeter %.0f -> %.0f mm"
          % (RESTARTS, BEFORE / MM, AFTER / MM))
for r in REPORT:
    print("  note:", r)
if FAILED:
    print("UNROUTED:", FAILED)
if ISSUES:
    print("DRC PROBLEMS (%d):" % len(ISSUES))
    for p in ISSUES[:20]:
        print("  -", p)
else:
    print("verified: all nets connected, all clearances >= %.0f mil, "
          "no unrouted nets, pads match the schematic exactly" % (CLEAR * 10))


# ==========================================================================
#  Programmatic entrypoint
# ==========================================================================
# The board-building pipeline above runs at module import time, so the
# normal way to build a board is to set the environment and import:
#
#     import os, sys
#     os.environ['SWEEP'] = '1'
#     os.environ['PLANE_PREFILTER_ONLY'] = '1'
#     sys.path.insert(0, 'tools')
#     import gen_pcb_smd
#
# That is deliberate: it means a caller that wants a dry-run, a unit test,
# or a targeted profile can control every knob through the environment
# before the single import that does the work, and the same code path
# produces the committed board.  This function is the documented single
# entrypoint for that pattern - a no-op, but its presence means callers
# can write ``gen_pcb_smd.main()`` and have one obvious place to look.
# Last, so every other artifact is still written and the verdict is still
# printed: a run that could not redraw the committed preview is a FAILED
# run.  SWEEP=1 exits long before this and writes no artifacts at all, so
# searches are unaffected.
if not _PNG_OK:
    raise SystemExit(1)


def main():
    """Programmatic entrypoint for the generator (no-op).

    The build has already happened by the time this is called - see the
    module docstring.  Keyword arguments are accepted and ignored; set
    the corresponding environment variables (SEED, SWEEP,
    PLANE_PREFILTER_ONLY, ROUTER, GRID, ...) before importing instead.
    """
    return None


if __name__ == '__main__':
    main()
