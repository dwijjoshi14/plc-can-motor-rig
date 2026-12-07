# CAN motor rig: drive, IO node and an acceptance checker

[![ci](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml)

A bench rig for a motor control bus. The message contract is a DBC file, not a paragraph
of prose, and the rig ships with a simulated drive and I/O node plus an acceptance
checker that runs against either the simulator or real hardware. The point is that the
thing verified on a laptop is the exact procedure that will be run when the hardware is
plugged in.

```text
   PLC (day 2)                drive node                IO node
  speed commands  --------->  follows the demand   ----  estop button
  fault resets                two watchdogs            guard switch
  heartbeat                   thermal model             relays
        |                          |                       |
        +-------- CAN 2.0A, 250 kbit/s, 11 bit ids --------+
                                   |
                          acceptance checker (day 1)
                          same script, simulator or bench
```

## Status: day 1 of a 3 day build

This is deliberate and stated up front.

| Part | State |
| --- | --- |
| CAN contract, DBC, protocol document | **done** |
| Simulated drive and I/O node with watchdogs and a thermal model | **done** |
| Acceptance checker, 15 checks, runs against simulator or hardware | **done** |
| Tests and CI | **done**, 35 tests |
| PLC program in IEC 61131-3 structured text | day 2 |
| Real bench, two nodes, terminators, measured frames | day 3, and nothing here has touched hardware |

## What is measured today

| Item | Value |
| --- | --- |
| Tests | 35, all passing, no sleeps in the logic tests |
| Acceptance checks | 15 of 15 pass against the simulator |
| Normal stop from 2000 rpm | 1.12 s, at the documented 1800 rpm/s |
| Quick stop from 2000 rpm | 0.34 s, at 6000 rpm/s |
| Command timeout | trips at 1.0 s of silence |
| Heartbeat watchdog | trips at 1.5 s after the last PLC heartbeat |

## The contract is the DBC

[`can/motor_rig.dbc`](can/motor_rig.dbc) is imported by the Python layer, by cantools in
the tests, and by any PLC tool or CAN analyser on the bench. Nothing restates the byte
layout, so a message that is not in the DBC cannot be sent by this code at all. Seven
messages, described in full in [`docs/protocol.md`](docs/protocol.md):

| Id | Message | Period | Direction |
| --- | --- | --- | --- |
| 0x010 | `NODE_HEARTBEAT` | 500 ms | every node |
| 0x020 | `ESTOP_BROADCAST` | on event | any node |
| 0x100 | `CMD_SPEED` | 100 ms | PLC to drive |
| 0x101 | `CMD_FAULT_RESET` | on event | PLC to drive |
| 0x180 | `DRIVE_STATUS` | 100 ms | drive |
| 0x200 | `IO_STATUS` | 100 ms | IO node |
| 0x300 | `PLC_STATUS` | 200 ms | PLC |

Identifiers are chosen so priority follows importance: a lower identifier wins
arbitration, so the emergency stop sits at 0x020 above every command and status frame.
An early draft had it at 0x7FF, which is the lowest priority a standard frame can have,
and that would have made the stop button queue behind telemetry.

## Safety behaviour, which is most of the work

A motor bus is not a data logger. Four mechanisms, and each one exists for a failure the
others miss:

1. **Command timeout, 1 s.** `CMD_SPEED` doubles as a keep alive, so a crashed,
   unplugged or rebooted controller cannot leave the motor turning.
2. **Heartbeat watchdog, 1.5 s.** Arms on the first PLC heartbeat and only trusts node 1.
   Catches a PLC that is still on the bus but no longer running its program. If a PLC
   never sends a heartbeat at all, the command timeout is what protects the machine, and
   that path is tested separately.
3. **Latched emergency stop.** Any node may broadcast it, and releasing the button does
   not restart the motor.
4. **Guarded, conditional reset.** Needs a magic byte, needs the drive below its re-arm
   temperature, and needs a human decision. A reset that succeeds while the fault
   condition is still present is how a fault becomes damage.

Each of those has a test, and each has an acceptance check that exercises it over the bus
rather than by calling a method.

## Run it

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows; source .venv/bin/activate elsewhere
pip install -r requirements.txt

python -m pytest                       # 35 tests
python -m rigcan.check --simulate      # 15 acceptance checks, exits non zero on failure
python -m rigcan.sim --seconds 2       # watch the simulated nodes talk
```

`--simulate` runs the drive and I/O node in this process. Nothing about the checks
changes on hardware:

```bash
python -m rigcan.check --interface socketcan --channel can0    # Linux
python -m rigcan.check --interface pcan --channel PCAN_USBBUS1 # Windows, PEAK adapter
python -m rigcan.check --interface vector --channel 0          # Windows, Vector
```

`--interface` is any python-can backend, so a USB to CAN adapter, a PEAK, a Vector, a
Kvaser or a Raspberry Pi with an MCP2515 all work the same way. If a check fails on the
bench, the failure names the behaviour that is wrong and prints what it saw.

## Hardware it will need, on day 3

- Two CAN nodes at minimum: one running this drive model, one acting as the PLC. Simplest
  and cheapest is two Raspberry Pi Picos or an ESP32 plus a USB to CAN adapter, which
  also gives the PC a live view.
- Two 120 ohm terminators, one at each physical end of the bus.
- Twisted pair for CAN_H and CAN_L, common ground. Under a metre at 250 kbit/s is
  forgiving, but a missing terminator produces intermittent frame errors that look
  exactly like software bugs, so it goes in the checklist.

Nothing above has been bought or connected yet. The budget is about $30 to $60 depending
on which adapters are already on hand.

## What day 2 and day 3 add

**Day 2:** the PLC side in IEC 61131-3 structured text, with keep alive, start/stop
latch, ramp and fault handling, plus a test that replays the Python model's decisions and
asserts the structured text produces the same outputs for the same frames. Cross checking
the two implementations against each other is the reason the Python model exists.

**Day 3:** the bench checklist, wiring photographs or a diagram, measured cycle times and
bus load, and a results file with the same 15 checks. Only then does this repository claim
anything about real hardware.

## Limits, stated now

- **No hardware has been touched.** Every number above comes from the simulator, and the
  simulator is a model, not a motor.
- **The drive model is deliberately simple**: first order speed, current and thermal
  behaviour with an acceleration limit. It is enough to exercise the protocol and the
  watchdogs, and it is not a motor model.
- **One drive, one IO node.** Multi axis synchronisation, cyclic synchronous modes and
  CANopen or J1939 profiles are out of scope; this is a bare 2.0A frame layout.
- **No error frame injection.** The simulator counts malformed frames instead of raising,
  which is tested, but bus-off recovery is not simulated.
