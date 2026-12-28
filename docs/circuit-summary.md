# Circuit summary

The short version of [`circuit-notes.md`](circuit-notes.md), which has the full
explanation and the design equations.

## Stages

Designators below are the **four-dual** drawing's. On the quad variants —
including the board — the same eight sections are U1A–D and U2A–D; that
mapping, and every part the board adds beyond the filter, is in
[`circuit-notes.md`](circuit-notes.md#function-blocks-on-the-smd-board).

| | Filter 1 | Filter 2 |
|---|---|---|
| Summing amp (high-pass out) | U1B → **HIGH** | U3A → **MID** |
| Integrator 1 (bandpass, feedback only) | U2A | U3B |
| Integrator 2 (low-pass out) | U2B → filter 2 | U4A → U4B → **LOW** |
| Frequency pot | VR1 (dual 20k) | VR2 (dual 20k) |
| Integrator caps | C1, C2 | C3, C4 |
| Q resistor | R3 = 12k | R13 = 12k |

Q = (5.6k + Rq) / (3 × Rq): 11k2 gives exactly 0.5 (Linkwitz-Riley), 11k gives
0.503, 12k gives 0.489, 5k04 gives Butterworth (Q = 0.707, 3 dB peak in the
summed response). The stock variant keeps the published 12k; the retuned
variant uses 11k, which is a stock value and four times closer to ideal.

The inverter U4B sits on the **bass** output rather than the midrange because
U3A, the input amplifier of the second filter, is already inverting.

TP1 and TP2 sum each filter's high-pass and low-pass outputs through 10 k
resistors; the signal nulls at the crossover frequency, so you can measure it
exactly with an oscillator. They're optional — the ESP PCB omits them.

## Tuning ranges

![Crossover tuning ranges](crossover-ranges.png)

The retuned ranges don't overlap, but that is **not** what keeps the response
flat — separation is. Because the two filters are tuned independently, nothing
stops you setting them close together, and ranges that merely abut still meet
at the boundary:

| Range layout | Closest possible setting | Sum error there |
|---|---|---|
| Stock ESP P148 | 1.42 : 1 | −2.62 dB |
| Retuned | 1.08 : 1 | −3.57 dB |

The outputs never swap — filter 1 is unaware of filter 2, so HIGH is
unaffected. What collapses is MID, whose passband *is* the gap between the two
corners: squeeze that gap and it thins out, and the summed response develops a
broad suck-out. The degradation is gradual and already measurable at 1.6 : 1,
so the rule is **keep the two points at least 3 : 1 apart** (~1.5 octaves) for
under 1 dB. That's setting discipline, not something the hardware enforces —
note the stock ESP values have the same exposure. Nothing is damaged or
unstable; turn VR2 back down and it recovers. Full detail in
[`circuit-notes.md`](circuit-notes.md#setting-the-two-points-too-close-together).

## Frequency range

`f = 1/(2πRC)`, where R sweeps from the series resistor alone to series + 20 k
pot. The series resistor therefore sets both the top frequency *and* the
max/min ratio:

| Variant | R7, R8 | C1, C2 | High/Mid | R17, R18 | C3, C4 | Mid/Low |
|---|---|---|---|---|---|---|
| Stock | 3.3k | 10 nF | 683 Hz – 4.82 kHz | 3.3k | 100 nF | 68.3 – 482 Hz |
| Retuned | 4.7k | 33 nF | 195 Hz – 1.03 kHz | 13k | 68 nF | 70.9 – 180 Hz |

Nothing else differs — same Q, same op-amps, same 20 k pots. Larger series
resistors also load the previous stage *less*, so this direction is safe; the
article only warns against going below ~2.2k.

Full explanation, design equations and frequency tables: [`circuit-notes.md`](circuit-notes.md).

## Additions to the original drawing

The ESP figures deliberately leave out supply wiring. This schematic adds it so
the netlist is complete:

* **J1** — ±15 V and ground input.
* **C5–C10** — 100 nF ceramic from each op-amp package's positive and negative
  supply pin to ground, as the article's text requires. Mount them right at
  the ICs; the board's placement search prices the distance directly.
* **C11, C12** — 10 µF bulk reservoir, one per rail.
* **R10/R11** and **R23/R24** — the unlabelled 10 k test-point resistors in
  Figure 2, given designators.

The `retuned-quad-smd` variant — the one the board is built from — adds more
still: a master volume, per-band volume trims, buffered outputs with DC
blocking and bleeders, and per-output muting with soft start. Every part and
what it does is listed in
[`circuit-notes.md`](circuit-notes.md#function-blocks-on-the-smd-board).
