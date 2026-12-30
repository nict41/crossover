# Building the board

What the routed SMD board is, how to order it, what you solder yourself, and
what is still unverified. Read [`design-review.md`](design-review.md) before
you order anything.

## The board

The file is `pcb/esp-p148-3way-crossover-retuned-quad-smd-pcb.json`.

| | |
|---|---|
| Size | 149.6 × 63.5 mm |
| Layers | Four |
| Footprints | 86: JLCPCB fits 69, and you solder the other 17 |
| Traces | 24 mil (0.61 mm) for signals, 32 mil (0.81 mm) for power and ground |
| Front edge, left to right | MASTER, LOW mute, LOW volume, MID/LOW frequency, MID mute, MID volume, HIGH/MID frequency, HIGH mute, HIGH volume |
| Rear edge, left to right | Line input, LOW, MID, HIGH, power |

The controls and connectors are on the board itself, so there are no pots or
switches to wire up.

The stackup is L1 signal / **L2 solid GND plane** / L3 signal / L4 signal.
Two layers could not route this board once the three panel mute buttons
went into the front row — see
[`pcb-notes-smd.md`](pcb-notes-smd.md#the-stackup).

Every part that reaches an edge is pinned into one of two rows — the panel
row on the front, the connector row on the back — and nothing may sit
outside either, so the board edges land 1.27 mm behind them. See
[Two pinned edge rows](pcb-notes-smd.md#two-pinned-edge-rows).

Every SMD ground pad is **fanned out to the plane before any signal net is
routed** — a via on the pad, straight down. Repairing ground afterwards
does not work once the traces are down, and that is what used to leave
op-amp ground pins stranded.

Beyond the filter itself it carries buffered outputs with build-out
resistors, DC blocking and bleeders, a 47 kΩ line input, bulk and per-IC
supply decoupling, and **per-output muting with power-up soft start** — a
JFET shunting each buffer input, steering diodes so one button mutes one
band, and an RC that holds everything muted until the rails settle. The three mute buttons are **on the
board**, in the panel row beside the volume trims - right-angle push-lock
DPDTs, so their plungers come out of the board edge alongside the pot
shafts. `J6` carries only the optional panel LEDs, which light when a band
is playing. No audio leaves the board. Which parts do what, block
by block, is in
[`circuit-notes.md`](circuit-notes.md#function-blocks-on-the-smd-board).

![SMD board](../pcb/esp-p148-3way-crossover-retuned-quad-smd-pcb.png)

The same board as it should look in matte black with a gold finish. The curves at
the top left are its own three responses, in bare plated copper.

![The board in matte black and gold](../pcb/esp-p148-3way-crossover-retuned-quad-smd-finish.png)

```text
board 149.6 x 63.5 mm | 86 footprints | 242 pads | 236 tracks | 101 vias
verified: all nets connected, all clearances >= 8 mil, no unrouted nets,
          pads match the schematic exactly
```

The three outputs are in the same order as the front panel, and the power block
is at the far end from the input so the two sets of wires never run together.
Each mute button is beside the volume trim it mutes. The board lies **flat in the
enclosure, perpendicular to the front panel**, with right-angle pots and
right-angle switches on the front edge and their shafts and plungers
through the panel — the way a small amplifier board is usually arranged.
The frequency pots carry their sweep range on the silkscreen. The volume controls are single-gang
audio-taper pots (Alps RK097 pattern) wired as attenuators; the frequency
pots are the standard 9 mm dual-gang pattern. There
are no locating-boss holes, deliberately; see [Known limitations](#known-limitations).

**Drilling the panel:** [`panel-drilling.md`](panel-drilling.md)
is generated from the same placement as the copper, and gives the X of every
shaft and plunger from the board's left edge, the two pitches the row uses,
and where the four mounting holes actually ended up. Regenerate the board
and that file follows it, so it cannot drift from the part positions the way
a measured-off-the-preview drawing would.

Routing is checked by geometry that doesn't reuse the router's own bookkeeping:
exact pairwise clearance between every copper feature, union-find connectivity
per net, mounting-hole keepout, footprint-courtyard overlap, and pad-set
equality with the schematic. Those checks have caught real defects that would
otherwise have reached the fab, including a pre-existing footprint overlap
between two adjacent parts that nothing before the courtyard check could even
detect — see [`pcb-notes-smd.md`](pcb-notes-smd.md).

Part numbers were looked up live against the JLCPCB parts API; **re-check stock
before ordering**. Export Gerbers, BOM *and* CPL from EasyEDA rather than using
the CPL in this repo — a CPL's origin has to match the Gerbers, and only EasyEDA
knows that at export time.

JLCPCB won't assemble through-hole parts. **69 of the 86 footprints are
machine-placed**; the 17 you solder yourself are all through-hole and all of
them are edge or panel hardware:

* `VR1`–`VR6` — the six pots
* `SW1`–`SW3` — the three mute buttons
* `J1`–`J5` — power in, line in, and the three outputs
* `J6` — the optional panel-LED header
* `TP1`, `TP2` — the two test points

## Ordering

Buy one mute button first and [check it with a meter](first-test.md#before-you-order):
if its contacts work the other way round, the board has to change before you order
it.

The steps are in [Ordering](pcb-notes-smd.md#ordering). Rebuild the copper areas
first: see [What to check once it is open](importing.md#what-to-check-once-it-is-open).

For the look in the picture above, choose **matte black** solder mask, white
silkscreen and the **ENIG** (gold) surface finish. They usually cost more, and
nothing in the layout depends on them. With the cheaper tin finish the response
curves come out silver.

When the boards arrive, follow [Assembly and first test](first-test.md).

## Getting the most out of it

The circuit is already lean, so build effort is easy to spend in the wrong
place. In order of what actually measures:

1. **Match within each filter.** The two integrator caps (C1/C2, C3/C4) and the
   two series resistors need to match *each other* — absolute value only sets
   the range. A mismatch acts exactly like pot mistracking, moving f0 and Q by
   its square root: 10 % costs −0.41 dB, 20 % costs −0.79 dB. Use 1 % resistors
   and matched caps; 5 % is fine everywhere else.
2. **Buy pot tracking, not exotic op-amps.** Same maths applies to the two
   gangs. And don't fit log-taper pots for a more even frequency scale — their
   gang tracking is much worse, and it lands straight on Q.
3. **Q resistor 11k, not 12k** — already done in the retuned variant. Free.
4. **Two quads instead of four duals** — shipped as the `retuned-quad`
   variant. The circuit splits perfectly at the filter boundary, four sections
   each, so one quad per filter: half the ICs, half the bypass caps, smaller
   board, no circuit change. Drawn with the MC33079 (closest in character to
   the NE5532); any standard quad pinout drops in — OPA1644, OPA4134,
   LME49740, TL074.

Things that look like simplifications but aren't: the input buffer U1A keeps
source impedance out of the Q and gain; the integrators have no DC feedback of
their own, so the state-variable loop must stay intact. Detail in
[`circuit-notes.md`](circuit-notes.md#where-accuracy-actually-pays).

## Building notes

* NE5532 is what the article specifies, for noise. Any decent audio dual op-amp
  will work.
* The 5.6 k resistors were 10 k in earlier versions of the article; 5.6 k was
  chosen to reduce thermal noise. Anything up to 10 k is fine, above that isn't
  recommended.
* To move a frequency range, change the integrator capacitors — smaller caps
  give a higher range. 4.7 nF in filter 1 gives roughly 1.45 kHz – 10 kHz.
  Watch that a test tweeter isn't driven below its rated minimum frequency.

## Known limitations

### Of the schematics

These apply to the four `schematic/` variants. **None of them applies to the
routed board** — it has real footprints, real LCSC part numbers and a
verified layout; see the next list for its limitations.

* **Op-amps are drawn as separate sections** (U1A/U1B, U2A/U2B, …) rather than
  as multi-part components, so the BOM lists eight NE5532s where you only need
  four dual packages. Before PCB layout, merge each pair onto one DIP-8/SOIC-8
  part in EasyEDA. Supply pins 8 and 4 appear on the A section of each package
  only, which is the usual convention.
* **VR1 and VR2 are two dual-gang 20 k pots**, drawn as four gangs (VR1A, VR1B,
  VR2A, VR2B). Both gangs of a pot must track reasonably well.
* **VR3–VR6 are single-gang audio-taper pots** — three band trims and a
  master. They are passive attenuators, not part of any filter.
* **Footprints are placeholders** in the schematics. Assign real ones from the
  EasyEDA/LCSC library for your parts (axial vs. 0805, pot body, etc.). The
  package names in `bom/bom*.csv` come from the schematics too, so for the board
  go by [`parts.md`](parts.md): its terminal blocks are 3.5 mm pitch, not 5.08 mm.
* One deliberate wire crossing per filter, where the low-pass feedback rail
  crosses the high-pass rail. Crossings without a junction dot do not connect.

### Of the routed board

* **Nothing here has been built or measured.** It is verified against its own
  netlist, its own geometry, and — since the simulation work — its own
  behaviour in ngspice. All three are different claims from "it works on a
  bench".
* **The simulation cannot predict THD.** The op-amp is a behavioural
  macromodel with no device-level nonlinearity, so the distortion floor it
  reports is a measurement artefact. It is good for topology questions —
  does a device conduct when it should not, where do the crossover points
  land, what DC reaches the output — and useless for a distortion figure.
* **Winding both frequency knobs together collapses the mid band.** The
  two ranges deliberately do not overlap (73–186 Hz and 195 Hz–1.03 kHz),
  but they are *adjacent*: set both to the near end and the mid band is
  9 Hz wide, peaks 11.7 dB down, and the summed response has a 3.6 dB
  hole. Nothing prevents it and nothing on the panel warns about it —
  keep the two knobs apart.
* **The pots have no locating-boss holes.** The pot, SOIC-14 and
  electrolytic footprints have been checked against datasheets and corrected
  (see [`decisions.md`](decisions.md)), but the board drills no holes for
  locating bosses. If your pots have them, drill for them before soldering:
  a hole in the wrong place is a re-order, a missing one is a hand drill.
* **Part rotation has not been seen in JLCPCB's preview.** The angles in this
  repo's CPL are checked against LCSC's own footprints. If the preview of the
  EasyEDA export shows a part turned, use the angle from
  `bom/jlcpcb-cpl-retuned-quad-smd.csv`.
* **Whether the silkscreen renders after import is untested.** Our `TEXT`
  shapes carry no pre-rendered glyph path, which is normal for generated
  files and expected to work — but it is the one thing that cannot be
  checked without importing.
* **The board is past JLCPCB's 100 × 100 mm price tier** at 149.6 mm on its
  long side. That is set by the nine front-panel controls, not by routing:
  a control costs panel width whatever the router does.
