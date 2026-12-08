# CAN motor rig: drive, IO node, PLC program and an acceptance checker

[![ci](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml)

A bench rig for a motor control bus. The message contract is a DBC file, not a paragraph
of prose, and the rig ships with a simulated drive and I/O node plus an acceptance
checker that runs against either the simulator or real hardware. The point is that the
thing verified on a laptop is the exact procedure that will be run when the hardware is
plugged in.

```text
   PLC program                drive node                IO node
  speed commands  --------->  follows the demand   ----  estop button
  fault resets                two watchdogs            guard switch
  heartbeat                   thermal model             relays
  start/stop latch                 |                       |
        |                          |                       |
        +-------- CAN 2.0A, 250 kbit/s, 11 bit ids --------+
                                   |
                          acceptance checker
                          same script, simulator or bench
  plc/plc_main.st  <-- executed by rigcan.st, cross-checked by rigcan.replay
```

## Status: day 2 of a 3 day build

This is deliberate and stated up front.

| Part | State |
| --- | --- |
| CAN contract, DBC, protocol document | **done** |
| Simulated drive and I/O node with watchdogs and a thermal model | **done** |
| Acceptance checker, 15 checks, runs against simulator or hardware | **done** |
| PLC program in IEC 61131-3 structured text, `plc/plc_main.st` | **done** |
| Differential replay, structured text against a Python reference | **done** |
| Tests and CI | **done**, 59 tests |
| Real bench, two nodes, terminators, measured frames | day 3, and nothing here has touched hardware |

## What is measured today

| Item | Value |
| --- | --- |
| Tests | 59, all passing |
| Acceptance checks, host driving the rig | 15 of 15 |
| Acceptance checks, the PLC program driving the rig | 26 of 26 in total, 11 of them new on day 2 |
| Replay scenarios | 14, agreeing over 1,693 scans |
| Normal stop from 2000 rpm | 1.12 s, at the documented 1800 rpm/s |
| Quick stop from 2000 rpm | 0.34 s, at 6000 rpm/s |
| Command timeout | trips at 1.0 s of silence |
| Heartbeat watchdog | trips at 1.5 s after the last PLC heartbeat |
| Program heartbeat | 250 ms square wave, three drive watchdog windows to the second |
| Reset guard window | the button must be held 0.5 s before anything is cleared |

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

## The PLC program is real structured text, and it is executed

[`plc/plc_main.st`](plc/plc_main.st) is IEC 61131-3 structured text: a `PROGRAM`, two
`STRUCT` types, `IF` / `ELSIF` / `ELSE`, `TON` timers and `TIME` literals. No vendor
libraries, no function block methods, nothing that would not import into a PLC tool.

It is not a document that sits next to the code. `rigcan.st` loads that file, parses the
statements and runs them, and the acceptance checker puts the result on the bus as a
node. When the check says the motor reached 1200 rpm, the thing that produced the
commands was the `.st` file.

| Layer | What it is | Why |
| --- | --- | --- |
| `plc/plc_main.st` | the deliverable | what a PLC would run |
| `plc/plc_main.st.expected` | the published interface | editing one side alone fails the build |
| `rigcan.st.StructuredTextPlc` | an interpreter for the subset used | executes the real file, raises on anything it does not understand |
| `rigcan.st.PythonPlc` | the same logic written by hand | a second opinion, not the deliverable |
| `rigcan.st.replay` | scans both over one trace | a disagreement names the scan and the member |

Two copies of a logic block are a liability unless something forces them to agree, so
there are three guards: the interface check compares the `.st` file, the published
interface and the Python types against each other; the replay diffs every output of every
scan across 14 scenarios; and one test hands the replay a deliberately broken reference
and asserts that it reports the difference. A harness that can only ever agree verifies
nothing.

The interpreter is a subset, on purpose. It implements assignment, `IF`/`ELSIF`/`ELSE`,
`TON` and the operators this program uses, and it raises `StructuredTextError` on any
other construct rather than skipping it. That is what makes "the replay passed" mean
something.

### Reset is hold to confirm

The reset is the part worth reading. It needs the button held for 500 ms, the drive at or
below its 80 C re-arm temperature, and it sends one `CMD_FAULT_RESET` and one
`ESTOP_BROADCAST` reset rather than repeating them for as long as the button is down. A
short bump clears nothing, which the acceptance check verifies on the bus, not by calling
a method.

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

python -m pytest                       # 59 tests
python -m rigcan.check --simulate      # 15 acceptance checks, exits non zero on failure
python -m rigcan.check --simulate --plc   # 26 checks, with the PLC program on the bus
python -m rigcan.replay                # 14 scenarios, structured text against reference
python -m rigcan.replay --list         # scenario names and scan counts
python -m rigcan.sim --seconds 2       # watch the simulated nodes talk
python -m rigcan.sim --plc --start --setpoint 900 --seconds 3   # the program driving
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

## What day 3 adds

The PLC program is done and the acceptance checker now drives the rig through it. What is
left is the bench: the checklist, a wiring diagram, measured cycle times and bus load, and
a results file from the same script run against two real nodes. Only then does this
repository claim anything about real hardware.

One honest gap between day 2 and a factory: the structured text has been executed by this
repository's interpreter and replayed against a reference model, but it has not been
compiled by a vendor toolchain. Codesys, TwinCAT and OpenPLC all accept `TON` and `TIME`
literals, and the program avoids anything vendor specific, but claiming "it compiles in
Codesys" without running Codesys would be a claim I cannot back up.

## Limits, stated now

- **No hardware has been touched.** Every number above comes from the simulator, and the
  simulator is a model, not a motor.
- **The drive model is deliberately simple**: first order speed, current and thermal
  behaviour with an acceleration limit. It is enough to exercise the protocol and the
  watchdogs, and it is not a motor model.
- **One drive, one IO node.** Multi axis synchronisation, cyclic synchronous modes and
  CANopen or J1939 profiles are out of scope; this is a bare 2.0A frame layout.
- **The structured text interpreter is a subset.** It executes what this program uses and
  refuses anything else. It is not a compiler, it does not check types, and the program
  has not been through a vendor toolchain.
- **No error frame injection.** The simulator counts malformed frames instead of raising,
  which is tested, but bus-off recovery is not simulated.
