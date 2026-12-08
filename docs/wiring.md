# Wiring the bench

Two nodes, one pair of wires, two resistors. This is the whole bench.

Nothing here has been built yet. This page is the plan, written down before the parts
arrive so the build is not improvised, and it is what `docs/bench-procedure.md` refers to.

## The bus

```text
        terminator                                             terminator
        120 ohm                                                120 ohm
           |                                                      |
  +--------+--------+-------------------+-------------------+-----+--------+
  |                 |                   |                   |              |
  |  CAN_H ---------+-------------------+-------------------+--------------+  CAN_H
  |                 |                   |                   |
  |  CAN_L ---------+-------------------+-------------------+-----------------------------  CAN_L
  |                 |                   |                   |
  |  GND -----------+-------------------+-------------------+-----------------------------  GND
  |                 |                   |                   |
[ PLC node ]   [ Drive node ]      [ IO node ]        [ USB-CAN adapter ]
 Pico + MCP2515  Pico + MCP2515     Pico + MCP2515      to the PC running
                                                        python -m rigcan.check
```

- **CAN_H and CAN_L** are a twisted pair. Twist them together for the whole run, not two
  separate wires lying side by side, which is what makes a bus pick up noise.
- **Ground** is a third wire, shared by every node and the adapter. Without it the
  transceivers reference different 0 V and the differential pair stops being differential.
- **Exactly two terminators, 120 ohm each, one at each physical end.** Two nodes plus an
  adapter on a short bench means the ends are the two far nodes. A third terminator, or a
  module that has one built in and is not at an end, loads the bus and causes errors that
  look exactly like software faults.
- Keep the whole thing under a metre. At 250 kbit/s this is forgiving, but it is not
  forgiving of a missing terminator.

## Node pinout, Raspberry Pi Pico with an MCP2515 module

The MCP2515 is a CAN controller with an SPI interface; the module carries the transceiver
as well, usually a TJA1050 or an MCP2551. Both are 5 V parts and the Pico is 3.3 V, which
is the one detail that catches people out.

| MCP2515 module | Pico | Note |
| --- | --- | --- |
| VCC | 3V3(OUT) pin 36 | **not** 5 V, and not VBUS |
| GND | GND pin 38 | common ground, shared with every other node |
| CS | GP17 | SPI0 chip select |
| SO (MISO) | GP16 | SPI0 RX |
| SI (MOSI) | GP19 | SPI0 TX |
| SCK | GP18 | SPI0 clock |
| INT | GP20 | optional, the polling loop does not need it |
| CAN_H | bus CAN_H | |
| CAN_L | bus CAN_L | |

At 3.3 V an MCP2515 module's transceiver is below its datasheet minimum, which in practice
works on a short bench but is outside spec. Two honest options: power the module's
transceiver side from 5 V and level shift the SPI lines, or use an SN65HVD230 (a 3.3 V
transceiver) with a bare MCP2515. The BOM lists both and the parts list says which is which.

The MCP2515 also needs a crystal: 8 MHz for the usual modules, 16 MHz for some bare chips.
The bit timing registers differ between them, so note which one is on the board before
writing the driver configuration.

## Termination, measured not assumed

With everything powered down and disconnected from the adapter, a multimeter across CAN_H
and CAN_L reads **about 60 ohm**: two 120 ohm resistors in parallel. That is the number to
expect. Readings of 120 ohm mean one terminator is missing, about 40 ohm means there are
three, and an open circuit means none.

`python -m rigcan.bench --profile hardware --termination-ohms 60.2` is how that reading
gets into the results file. The check cannot pass without it, by design.

## The IO node

The IO node is the one with the physical stop button, and it exists so the emergency stop
is a real electrical input and not a software flag.

| Function | Pico pin | Wiring |
| --- | --- | --- |
| Emergency stop | GP14 | normally closed push button to GND, internal pull-up. Pressing it opens the circuit, which is the fail-safe direction |
| Guard switch | GP15 | normally closed switch to GND, internal pull-up |
| Relay 1 | GP13 | through a transistor, never directly: a Pico pin sources about 4 mA |
| Relay 2 | GP12 | as above |

Normally closed matters. A wire that falls off a normally open stop button looks exactly
like a button nobody pressed, and a stop button that fails safe is the entire point of
having one.

## Power

- The Picos take 5 V on VSYS or USB. Use a powered USB hub or separate supplies, not the
  same laptop port for three boards.
- Do **not** power the motor from the bench supply in this build. There is no motor and no
  drive; the drive node is a Pico running the model in `rigcan/nodes.py`. The bench proves
  the bus, the timing and the safety logic, not the power stage.
- If a later version drives a real motor, the emergency stop must break the drive's enable
  in hardware, not only send a frame. A CAN message cannot be the last line of defence for
  a spinning shaft.

## What the bench deliberately does not include

- **No real drive.** The drive's thermal model, current model and ramp behaviour are
  simulated on a Pico. A real drive would replace that node and the protocol would not
  change.
- **No motor, no load, no encoder.** Speed is the model's own number.
- **No isolated transceivers.** Isolation matters near a real inverter; on a 5 V bench it
  does not, and it doubles the cost.
