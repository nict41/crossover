# Assembly and first test

What to solder, in what order, and how to check the board before it goes
anywhere near an amplifier.

> [!WARNING]
> Nobody has built this board yet. The steps and figures here come from the
> design and the simulation, not from a finished one. If something measures
> differently, trust the meter and stop.

- [What you need](#what-you-need)
- [Before you order](#before-you-order)
- [Solder the through-hole parts](#solder-the-through-hole-parts)
- [Check it without power](#check-it-without-power)
- [First power-up](#first-power-up)
- [Check the signal path](#check-the-signal-path)
- [Measure the crossover points](#measure-the-crossover-points)
- [Connect the amplifiers](#connect-the-amplifiers)
- [If something is wrong](#if-something-is-wrong)

## What you need

- The assembled board and the parts listed under
  [Hand-soldered](parts.md#hand-soldered-17-footprints)
- A soldering iron and a multimeter
- A regulated ±15 V supply, ideally with a current limit
- A signal source: a function generator, or a phone or computer playing test tones
- An oscilloscope, or a multimeter that reads AC millivolts at audio frequencies

## Before you order

Two things about the mute buttons could not be settled from the datasheet, and
the pots are worth a check too. Test one of each with a meter before you order
boards:

1. **Which contacts close when it latches in.** The board assumes the middle pin
   of each row joins the pin furthest from the plunger. If yours joins the nearer
   one, the board needs [one setting changed](circuit-notes.md#the-mute-buttons).
2. **That the metal frame is isolated** from all six contacts. The board connects
   the frame to ground.
3. **Which way the pot turns.** Hold it with the shaft towards you and the pins
   down. Turned fully anticlockwise, the middle pin should read close to 0 Ω to the
   left-hand pin.

## Solder the through-hole parts

Work from the lowest part to the tallest, so that each one sits flat when the
board is turned over.

1. `J6`, if you want the panel LEDs
2. The terminal blocks, `J1` to `J5`, with the wire openings facing out of the board
3. The mute buttons, `SW1` to `SW3`. Solder the two frame lugs as well, because
   they take the force of each press.
4. The pots, `VR1` to `VR6`

`TP1` and `TP2` are bare pads. A short loop of wire in each makes them easy to clip on to.

Drill the panel first, using [Panel drilling](panel-drilling.md). Tack one pin of
each pot and button, slide the panel over the shafts and correct any that lean,
then solder the rest. If your pots have locating pegs, the board has no holes for
them, so drill those first.

The four volume pots look alike, so check their values before you solder them:

| Position | Part |
|---|---|
| `VR1`, `VR2` (frequency) | 20 kΩ linear, dual-gang |
| `VR3`, `VR4`, `VR5` (band volume) | 10 kΩ log, single |
| `VR6` (master) | 50 kΩ log, single |

## Check it without power

Use the resistance or continuity range, with nothing connected.

| Measure | Expect |
|---|---|
| +15 V to GND, −15 V to GND, and +15 V to −15 V at `J1` | No short. The reading climbs as the capacitors charge. |
| GND at `J1` to the ground pin of `J2`, `J3`, `J4` and `J5` | Close to 0 Ω |
| +15 V at `J1` to pin 4 of `U1`, `U2` and `U3` | Close to 0 Ω |
| −15 V at `J1` to pin 11 of `U1`, `U2` and `U3` | Close to 0 Ω |

Look at the board too: pin 1 of the three op-amps, the stripe on `D1` to `D4` and
the marking on the round capacitors should all match the silkscreen.

## First power-up

**Leave the amplifiers disconnected.** Check the wiring at `J1` twice. Its order is
+15 V, GND, −15 V, and there is no protection if the outer two are
[swapped](design-review.md#6-reverse-polarity-or-mis-wired-supply-destroys-both-op-amps).

1. Turn every volume down and set each mute button to its out position.
2. Set the supply's current limit to about 100 mA per rail and switch on. The design
   expects up to 48 mA on +15 V with all three LEDs lit, and less without them.
   Switch off at once if a rail reaches the limit or anything gets hot.
3. Measure pin 4 (+15 V) and pin 11 (−15 V) of each op-amp.
4. Measure DC at `J3`, `J4` and `J5`. Each should fall towards 0 V over the first
   minute, because a capacitor blocks DC from every output. Don't connect an
   amplifier to an output that stays away from 0 V.

## Check the signal path

Feed `J2` with a sine wave of about 0.5 V RMS. Turn the master and the three band
volumes fully up, set the MID/LOW knob to its lowest frequency and the HIGH/MID
knob to its highest.

| Input | Loudest at |
|---|---|
| 30 Hz | `J5` (LOW) |
| 300 Hz | `J4` (MID) |
| 5 kHz | `J3` (HIGH) |

The loudest output should be within about 2 dB of the input level. MID is always a little
quieter than the other two, which is
[normal](circuit-notes.md#setting-it-up-the-mid-band-is-always-the-quiet-one).

Turn each knob through its travel. Clockwise should always mean louder, or a higher
crossover frequency.

Then check the muting:

- Press each mute button in turn. Its band should drop by about 45 dB or more, to
  0.5 % of the level or less, and its LED should go out. The other two bands should not change.
- Switch the supply off, wait ten seconds and switch it on again while watching an
  output. The signal should stay muted for a moment, up to about a second, then
  come up.

## Measure the crossover points

Each test point adds one filter's high-pass and low-pass outputs. At the crossover
frequency the two cancel, so the signal at the test point almost disappears.

| Test point | Knob | Range |
|---|---|---|
| `TP1` | HIGH/MID | 195 Hz – 1.03 kHz |
| `TP2` | MID/LOW | 73 – 186 Hz |

1. Connect the oscilloscope or AC millivolt meter between the test point and GND.
   The master volume must be up; the band volumes and mutes make no difference.
2. Sweep the input frequency slowly until the reading is at its lowest.
3. That frequency is the crossover point. Turn the knob and repeat to reach the
   frequency you want.

A deep null also shows that the two halves of that filter match. For stereo, set
both boards this way, because knob positions on two pots rarely agree.

Keep the two points [at least 3 : 1 apart](circuit-notes.md#setting-the-two-points-too-close-together),
for example 150 Hz and 450 Hz or more.

## Connect the amplifiers

1. Switch everything off. Connect `J3` to the tweeter amplifier, `J4` to the midrange
   amplifier and `J5` to the woofer amplifier, using screened cable. Each has its own
   ground, so don't join them at the board.
2. Turn the master volume down.
3. Switch on the crossover first, wait a few seconds, then switch on the amplifiers.
   When you finish, switch the amplifiers off first.
4. Make the first listening test quietly, with speakers you can afford to lose. Check
   that each driver is playing the right band before you turn it up.

## If something is wrong

| What you see | Look at |
|---|---|
| A rail hits the current limit | The supply wiring at `J1`, then the direction of the op-amps and round capacitors |
| A band is silent with its button out and plays with it in | The button latches the other way; see [Before you order](#before-you-order) |
| One band is always silent | Its volume pot and mute button. The button's LED feed at `J6` shows which state it is in. |
| All bands are silent | The master volume, then both rails. A missing −15 V keeps every band muted. |
| The mid band is quiet | The two frequency knobs are too close together |
| No clear null at a test point | The two gangs of that filter's pot, then its capacitors and series resistors |
| A thump at switch-off | The mute acts [late when power is removed](design-review.md#9-the-power-down-mute-is-late-and-was-described-as-fast). Switch the amplifiers off first. |
| Hum | Unscreened output cables, or the output grounds joined together |

If you build one, please
[open an issue](https://github.com/nict41/crossover/issues) and say what you measured.
That would be the first real data for this board.
