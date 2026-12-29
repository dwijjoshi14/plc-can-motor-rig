# What is verified, and what is not

The distinction this page draws is the difference between "this code does what it says on a
machine I control" and "this code has driven a real bus". Only the first is true today.

## Verified, and reproducible on any laptop

Run `python -m pytest` and `python -m rigcan.bench --profile loopback` and you get all of
this on your own machine, against the simulator.

| Claim | How it is checked |
| --- | --- |
| The DBC is the only definition of the frame layout | the Python layer and the tests both read `can/motor_rig.dbc`; a frame not in it cannot be built |
| Eleven signals decode as documented | unit tests round-trip every signal through encode and decode |
| The PLC program's logic is the logic that runs | `rigcan.st` executes `plc/plc_main.st` itself and raises on any construct it does not implement |
| The structured text and the Python reference agree | 14 scenarios, 1,693 scans, every output compared |
| The state machine latches, and latching survives a release | acceptance checks drive it over a bus, not by calling methods |
| Command timeout trips at 1.0 s of silence | acceptance check plus unit test |
| Heartbeat watchdog trips 1.5 s after the last PLC heartbeat | acceptance check plus unit test |
| A reset needs the guard byte, a held button, and a cool drive | acceptance check for each rejection path |
| The emergency stop outranks every other frame | arbitration ids asserted, 0x020 above all commands |
| The drive ramps at 1200 / 1800 / 6000 rpm/s | measured from `DRIVE_STATUS` frames by least squares, not from two timestamps |
| The commissioning sequence reports honestly | tests assert the two hardware steps can never pass in loopback, and that a loopback results file records `hardware_validation: false` |
| The demo data is real recorded simulator output | `tests/test_record.py` checks the schema, the ordering, and that the session contains a latching stop and a command timeout |

`bench/results.json` in this repository is the loopback run: **14 passed, 0 failed, 2 not
run**. The two not run are termination resistance and the thermal trip, and they say so in
their own records rather than being quietly skipped.

## Not verified, and cannot be from here

| Claim | Why it is open |
| --- | --- |
| Frames survive a real differential pair | nothing here has been on a wire |
| Termination is 60 ohm | needs a meter across an unpowered bus |
| Any node's firmware works on an RP2350 or ESP32 | the nodes here are Python models |
| Real cycle time and bus load | measured only against a virtual transport, which cannot show a starved node |
| A drive's thermal trip at 95 C with an 80 C re-arm | needs a heat source; the bench step reports `not_run` without one |
| The structured text compiles in a vendor toolchain | it has been parsed and executed by this repository's interpreter, not by Codesys or TwinCAT |
| Behaviour when a frame is corrupted on the wire | error frames are counted, not injected; bus-off recovery is not modelled |
| That the emergency stop is safe | a CAN frame is not a safety device; a real build must break the drive enable in hardware |

## The honest summary

The software is finished and tested. The bench is designed, documented, costed and
tool-supported, and it has never been built. When `bench/results-hardware.json` exists with
a real date, real meter reading and real cycle times in it, that sentence changes. Until
then, any claim in this repository that sounds like hardware experience is a design
intention, and this page is where that is written down.
