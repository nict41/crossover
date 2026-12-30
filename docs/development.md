# Developing

[`AGENTS.md`](../AGENTS.md) is the one-page contract — it matters here more
than in most repositories, because almost everything in `schematic/`,
`pcb/`, `bom/`, `sim/` and several files in `docs/` is **generated**, and
editing the output instead of the generator is silently discarded.

```sh
python3 tools/check_all.py     # the gate: regenerate, verify, validate
```

Open work is in [`task-board.md`](task-board.md), marked by
whether it forces a board re-search (and so can only be done one at a
time). Measurements — kept *and* rejected — go in
[`decisions.md`](decisions.md).

## Regenerating

The schematic is generated, not hand-edited, so that the drawing and the netlist
can't drift apart:

```sh
python3 tools/gen_schematic.py      # schematics, previews, netlists, BOMs
python3 tools/gen_pcb_smd.py        # SMD board (routed; needs numpy)
python3 tools/gen_range_diagram.py  # docs/crossover-ranges.svg + .png
python3 tools/validate_fab.py --online   # EasyEDA import + JLCPCB limits
python3 tools/gen_spice.py && python3 tools/run_sim.py   # circuit simulation
```

`gen_spice.py` builds the ngspice deck from the **same netlist JSON the
board is built from**, so the thing that gets simulated cannot drift from
the thing that gets manufactured. `run_sim.py` then measures the crossover
points, the summed response, the DC at each output terminal, and the mute
chain. It needs `ngspice` (`apt install ngspice`).

`gen_pcb_smd.py` reads the netlist JSON that `gen_schematic.py` writes, so the
board cannot drift from the schematic — run them in that order.

Both need `cairosvg` for PNG output (`pip install cairosvg`); the SVGs are
written regardless.

The script places every component and wire on a 10 px grid, derives junction
dots from wire degree, then **re-extracts the netlist from the finished
geometry** and prints it. That extracted netlist is what's in `docs/netlist.txt`
— it is a check on the drawing, not a restatement of intent.

It builds every entry in `VARIANTS` and asserts that they all produce the same
netlist, so a retune that accidentally changed a connection would fail the
build rather than ship quietly.

## Repository layout

```text
schematic/   EasyEDA schematics (.json + .legacy.json), one pair per variant,
             each with a matching .svg / .png preview
pcb/         the routed SMD board (+ .svg / .png preview)
docs/        circuit-summary.md    — stages, tuning ranges, added parts
             circuit-notes.md      — how the circuit works, design equations
             importing.md          — opening the design in EasyEDA or KiCad
             building.md           — ordering, assembly and known limitations
             development.md        — this file
             pcb-notes-smd.md      — the board: layout, routing, verification
             design-review.md      — what could still go wrong
             panel-drilling.md     — GENERATED: front-panel hole positions
             first-test.md         — soldering order, first power-up, measuring
             parts.md              — GENERATED: the BOM, plus what you solder
             task-board.md         — open work, and what serialises
             decisions.md          — append-only log of what was measured
             subcircuits/          — GENERATED: one diagram per function block
             crossover-ranges.svg  — tuning-range diagram (+ .png)
             netlist.txt           — netlist extracted back out of the drawing
bom/         one bom-*.csv per variant, plus the JLCPCB BOM and CPL
tools/       gen_schematic.py     — generates the schematics
             gen_pcb_smd.py       — SMD PCB, routed + verified
             gen_range_diagram.py — generates the range diagram
             validate_fab.py      — EasyEDA import + JLCPCB limit checks
             placement.json       — INPUT: where every part sits, and the net order
             arrange_board.py     — writes it: the grid layout the board uses
             routes.json          — the traces and vias, for exactly that placement
             neaten_routes.py     — writes it: few bends, few vias, none in a pad
             neaten.c             — its path search
             refine_board.py      — tidies that placement, judged by the router
             find_board.py        — searches seeds/route orders for a new board
             gen_spice.py         — SPICE deck, from the same netlist as the board
             run_sim.py           — runs the circuit-verification suite
             place.py / anneal.c / canneal.py   — the placement anneal
             router.c / croute.py               — the grid maze router
             geom.c  / cgeom.py                 — the exact-geometry checks
kicad/       GENERATED: a KiCad 8 schematic, and a placed but unrouted board
sim/         GENERATED: the ngspice deck (crossover.net, models.lib,
             jfet-*.lib). Analysis decks and their results are not committed.
```

`place.py`, `router.c` and `geom.c` each have a Python reference
implementation beside the compiled one (`PLACER=py`, `ROUTER=py`,
`CGEOM=py`), so every compiled path can be checked against readable code.
