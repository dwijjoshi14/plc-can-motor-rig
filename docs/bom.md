# Bill of materials

Everything needed to put days 1 and 2 on a real bus. Prices were checked on **8 December
2026** at the Canadian retailers linked below, in the currency each one actually charges.
They move; treat them as estimates and confirm at checkout.

Nothing here has been bought.

## The short version

The earlier estimate in the README said "about $30 to $60". That is accurate **if you
already own a USB to CAN adapter**. If you do not, the adapter alone is the biggest line
item and the real total is closer to **CA$80 to $95**. Both numbers are below, labelled.

## Configuration A: cheapest complete bench (three microcontrollers)

Three nodes, exactly as the protocol describes: a PLC node, a drive node, and an IO node
with the physical stop button. The PC joins as a fourth node through the adapter.

| # | Item | Part / model | Qty | Unit | Ext. | Source |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Raspberry Pi Pico 2 (RP2350) | SC1631 | 3 | CA$6.95 | CA$20.85 | [PiShop.ca](https://www.pishop.ca/product/raspberry-pi-pico-2) |
| 2 | SPI CAN module, MCP2515 + TJA1050 | Universal Solder 26401 | 3 | CA$3.79 | CA$11.37 | [Universal Solder](https://www.universal-solder.ca/product/can-bus-microcontroller-interface-with-mcp2515-and-tja1050) |
| 3 | Termination resistor, 120 ohm, 1/4 W | any carbon film, 5% | 4 | CA$0.25 | CA$1.00 | local or the same order; a 10 pack is about CA$2 |
| 4 | USB to CAN adapter | InnoMaker USB2CAN-Module | 1 | US$34.99 (~CA$48) | ~CA$48 | [InnoMaker](https://www.inno-maker.com/product/usb-can/) |
| 5 | Breadboard, 2x half size | any | 2 | CA$6 | CA$12 | PiShop, Canada Robotix, Amazon.ca |
| 6 | Jumper wires, dupont | any | 1 pack | CA$5 | CA$5 | as above |
| 7 | Emergency stop button, normally closed | any 22 mm NC | 1 | CA$10 | CA$10 | optional but it is the point of the IO node |
| | | | | | **~CA$108** | with the button |

**Configuration A without the adapter and without the stop button: ~CA$50.** That is the
"CA$30 to CA$60" case: you already have a USB to CAN adapter, or you use a second Pico as a
USB bridge later.

## Configuration B: absolute minimum, two nodes

Two Picos, two CAN modules, two resistors, and the PC as the third node. The IO node's
button becomes a key press in the test tool instead of a physical input.

| Item | Qty | Ext. |
| --- | --- | --- |
| Raspberry Pi Pico 2, CA$6.95 | 2 | CA$13.90 |
| MCP2515 + TJA1050 module, CA$3.79 | 2 | CA$7.58 |
| 120 ohm resistors | 2 | ~CA$0.50 |
| Dupont wires and a breadboard | 1 | ~CA$10 |
| **Total, adapter already owned** | | **~CA$32** |

## Choices that matter, and why

**Pico 2 rather than Pico or ESP32.** The RP2350 has two SPI peripherals, plenty of RAM,
and it costs CA$7. An ESP32 works and has a built-in CAN controller (TWAI) on some variants,
which removes the MCP2515 entirely, but its toolchain is heavier for a bench that only needs
to move eight byte frames. Either is defensible; this is the one the BOM prices.

**MCP2515 module rather than a bare chip.** The module is CA$3.79 with the transceiver,
termination footprint and headers already on it. A bare MCP2515 plus an SN65HVD230 is the
electrically correct 3.3 V answer (see `docs/wiring.md`) and costs about CA$9 for the
transceiver module alone, for no benefit on a 5 V bench.

**The 5 V problem, stated plainly.** The TJA1050 on these modules is a 5 V part. Powered at
3.3 V it works on a short bench and is outside its datasheet. Two honest fixes: power the
module at 5 V and level shift the four SPI lines, or swap in an SN65HVD230 (3.3 V, about
CA$8.90 from [Geekworm](https://geekworm.com/products/sn65hvd230)). If the bus behaves
erratically after everything else is right, this is the first suspect.

**USB to CAN adapter.** Any `python-can` backend works: PEAK PCAN-USB, Kvaser, Vector,
CANable, InnoMaker, or a Raspberry Pi with an MCP2515 in SocketCAN mode. The code does not
care, because the acceptance script takes `--interface` and `--channel`. If a PEAK or a
Vector is already on the bench, skip this line entirely and save CA$48.

**Two terminators, not three.** Some of these modules ship with a 120 ohm resistor already
fitted and a jumper to enable it. Check before adding an external one: three terminators on
a two node bus is a 40 ohm load and intermittent frame errors that look like software bugs.

## What is deliberately not on the list

- **No motor, no drive, no power stage.** The drive node is a Pico running the model in
  `rigcan/nodes.py`. Buying a real drive (several hundred dollars) would not test anything
  this repository claims, and it would put mains-adjacent hardware on a student bench for no
  reason.
- **No isolated transceivers.** They matter beside a real inverter. Here they double the
  cost.
- **No enclosure, no labelled panel.** Nice later, not needed to run the checks.
