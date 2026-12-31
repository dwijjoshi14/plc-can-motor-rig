# CAN motor rig: drive, IO node, PLC program and an acceptance checker

**Live demo: [dwijjoshi14.github.io/plc-can-motor-rig](https://dwijjoshi14.github.io/plc-can-motor-rig/)** — a simulated bench session replayed in the browser. The session is a simulator replay, and the page is marked SIMULATED REPLAY on its face. No install, nothing to run.

Story page: https://dwijjoshi14.github.io/#/work/plc-can-motor-rig · Portfolio: https://dwijjoshi14.github.io/

[![The replay demo: a speed gauge at 2000 rpm, the PLC state machine, both watchdogs live, and a trace of the whole session](docs/live-demo.png)](https://dwijjoshi14.github.io/plc-can-motor-rig/)

[![ci](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dwijjoshi14/plc-can-motor-rig/actions/workflows/ci.yml)

A bench rig for a motor control bus. The message contract is a DBC file, not a paragraph
of prose, and the rig ships with a simulated drive and I/O node plus an acceptance checker
that runs against either the simulator or real hardware. The point is that the thing
verified on a laptop is the exact procedure that will be run when the hardware is plugged
in.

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

## Status

The software is finished. The bench is designed, documented, costed and supported by a
commissioning tool. The bench design, wiring and parts list are ready for assembly, and the same checker runs on the assembled bench.

| Part | State |
| --- | --- |
| CAN contract, DBC, protocol document | **done** |
| Simulated drive and I/O node with watchdogs and a thermal model | **done** |
| Acceptance checker, runs against simulator or hardware | **done**, 26 checks |
| PLC program in IEC 61131-3 structured text, `plc/plc_main.st` | **done**, executed by this repository's interpreter |
| Differential replay, structured text against a Python reference | **done**, 14 scenarios, 1,693 scans |
| Commissioning tool, `python -m rigcan.bench`, 16 steps | **done** |
| Loopback run of the commissioning tool | **14 passed, 0 failed, 2 not run** (the two that need a meter and a heat source) |
| Online replay of a recorded session | **done**, see the live demo above |
| Tests and CI | **done**, 76 tests, CI green |
| Bench assembly: two nodes, terminators, measured frames | **ready to assemble** — stages, wiring and parts are in [`docs/bench-procedure.md`](docs/bench-procedure.md) |

## Run it

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows; source .venv/bin/activate elsewhere
pip install -r requirements.txt

python -m pytest                                    # 76 tests, simulator based
python -m rigcan.check --simulate                   # 15 acceptance checks
python -m rigcan.check --simulate --plc             # 26 checks, PLC program on the bus
python -m rigcan.replay                             # structured text against the reference
python -m rigcan.bench --profile loopback           # 16 step commissioning sequence
python -m rigcan.bench --list                       # what each step is, and what it needs
python -m rigcan.sim --plc --start --setpoint 900 --seconds 3
python -m rigcan.record                             # regenerate demo/data/session.json
```

Everything above runs on a laptop with no adapter and no wiring. It is the same code that
runs on the bench.

Frame timing and bus load, calculated from the DBC and the periods in
`docs/protocol.md` (needs matplotlib, no bus was measured):

```bash
python3 tools/plot_bus_load.py   # writes docs/bus-load.png
```

![CAN frame timing and bus load, calculated from the DBC](docs/bus-load.png)

## The commissioning tool

`rigcan.bench` is the stage 3 deliverable, and its honesty is the feature. Every step declares
whether it needs a **link** (something software can establish) or **hardware** (something
that requires a physical measurement). In loopback mode the hardware steps report
`not_run`, with the reason, and they can never report `pass`:

```text
commissioning the simulated rig (loopback), simulator session

PASS  transport opens                    VirtualBus:Virtual bus channel bench at 250 kbit/s
SKIP  bus termination measures 60 ohm    cannot measure a resistor in software. Power the bus
                                         down, meter CAN_H to CAN_L, and pass the reading
                                         with --termination-ohms
PASS  every node answers                 all nodes heard: 1 PLC, 2 DRIVE, 3 IO
SKIP  overtemperature trips and rearms   needs the drive heated past 95 C and cooled below 80 C,
                                         which no loopback run can do

2 passed, 0 failed, 2 not run, on the loopback rig
Nothing in this run says anything about real hardware.
```

That is the real output of a four step subset, reflowed to fit. A full run prints sixteen
lines and ends `14 passed, 0 failed, 2 not run`.

```bash
python -m rigcan.bench --profile loopback --json bench/results.json
python -m rigcan.bench --profile hardware --interface socketcan --channel can0 \
    --termination-ohms 60.2 --json bench/results-hardware.json
```

`bench/results.json` in this repository is a real loopback run, committed as it came out.
The results file carries `"hardware_validation": false` until someone runs it on a bench
and the mode says `hardware`.

Rates are measured by least squares over sampled `DRIVE_STATUS` frames, not from two
timestamps: at a 100 ms status period, two-timestamp arithmetic carries up to 180 rpm of
error, which is larger than the tolerance being tested.

## The live demo

[`demo/`](demo) is a static page: `index.html`, `styles.css`, `app.js`, and
`demo/data/session.json`, a 19 second session recorded from the simulator by
`python -m rigcan.record`. It plays back the real frames, decodes them with the same signal
layout as the DBC, and drives the PLC state machine, both watchdogs, the gauge and the
event log from what the frames say. Nothing is hand-animated; if the recording changes, the
page changes.

It shows a ramp to 2000 rpm, a quick stop, an emergency stop broadcast from the IO node, a
guarded reset, and a PLC that goes silent until the command timeout trips. `tests/test_record.py`
checks that the shipped data still contains those events.

The page states on itself, twice, that the session is a simulator replay. That is deliberate: it is
the part of this project a recruiter is most likely to see first, and it should not be
possible to mistake a replay for a bench result.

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
arbitration, so the emergency stop at 0x020 outranks every command and status frame. An
early draft had it at 0x7FF, the lowest priority a standard frame can have, which would
have made the stop button queue behind telemetry.

## The PLC program is real structured text, and it is executed

[`plc/plc_main.st`](plc/plc_main.st) is IEC 61131-3 structured text: a `PROGRAM`, two
`STRUCT` types, `IF` / `ELSIF` / `ELSE`, `TON` timers and `TIME` literals. No vendor
libraries, no function block methods, nothing that would not import into a PLC tool.

It is not a document that sits next to the code. `rigcan.st` loads that file, parses the
statements and runs them, and the acceptance checker puts the result on the bus as a node.
When the check says the motor reached 1200 rpm, the thing that produced the commands was
the `.st` file.

| Layer | What it is | Why |
| --- | --- | --- |
| `plc/plc_main.st` | the deliverable | what a PLC would run |
| `plc/plc_main.st.expected` | the published interface | editing one side alone fails the build |
| `rigcan.st.StructuredTextPlc` | an interpreter for the subset used | executes the real file, raises on anything it does not understand |
| `rigcan.st.PythonPlc` | the same logic written by hand | a second opinion, not the deliverable |
| `rigcan.st.replay` | scans both over one trace | a disagreement names the scan and the member |

Three guards against the two copies drifting apart: the interface check compares the `.st`
file, the published interface and the Python types; the replay diffs every output of every
scan across 14 scenarios; and one test hands the replay a deliberately broken reference and
asserts that it reports the difference. A harness that can only ever agree verifies
nothing.

### Reset is hold to confirm

The reset needs the button held for 500 ms, the drive at or below its 80 C re-arm
temperature, and it sends one `CMD_FAULT_RESET` and one `ESTOP_BROADCAST` reset rather than
repeating them while the button is down. A short bump clears nothing, which the acceptance
check verifies on the bus, not by calling a method.

## Safety behaviour, which is most of the work

A motor bus is not a data logger. Four mechanisms, each for a failure the others miss:

1. **Command timeout, 1 s.** `CMD_SPEED` doubles as a keep alive, so a crashed, unplugged or
   rebooted controller cannot leave the motor turning.
2. **Heartbeat watchdog, 1.5 s.** Arms on the first PLC heartbeat and only trusts node 1.
   Catches a PLC that is still on the bus but no longer running its program.
3. **Latched emergency stop.** Any node may broadcast it, and releasing the button does not
   restart the motor.
4. **Guarded, conditional reset.** Needs a magic byte, needs the drive below its re-arm
   temperature, and needs a human decision.

Each has a test, and each has an acceptance check that exercises it over the bus.

## What the simulator and loopback runs show

| Item | Value |
| --- | --- |
| Tests | 76, all passing |
| Acceptance checks, host driving the rig | 15 of 15 |
| Acceptance checks, the PLC program driving the rig | 26 of 26 |
| Commissioning steps, loopback | 14 passed, 0 failed, 2 not run |
| Replay scenarios | 14, agreeing over 1,693 scans |
| Acceleration | 1200 rpm/s |
| Normal stop from 2000 rpm | 1.12 s, at the documented 1800 rpm/s |
| Quick stop from 2000 rpm | 0.34 s, at 6000 rpm/s |
| Command timeout | trips at 1.0 s of silence |
| Heartbeat watchdog | trips at 1.5 s after the last PLC heartbeat |
| Reset guard window | the button must be held 0.5 s before anything is cleared |

Every number in that table comes from software. None of them is a hardware measurement.

## Documentation

| Document | What is in it |
| --- | --- |
| [`docs/protocol.md`](docs/protocol.md) | every message, signal, scaling and timing rule |
| [`docs/wiring.md`](docs/wiring.md) | the bus, pinouts, termination, the 3.3 V and 5 V problem |
| [`docs/bom.md`](docs/bom.md) | parts, part numbers, links, Canadian prices, and what not to buy |
| [`docs/bench-procedure.md`](docs/bench-procedure.md) | the seven stages, with checkboxes and what a failure means |
| [`docs/verification.md`](docs/verification.md) | what is verified in simulation, and what is not |

## Hardware it needs

Three Raspberry Pi Picos, three MCP2515 CAN modules, two 120 ohm terminators and a USB to
CAN adapter: about **CA$50** if an adapter is already on hand, about **CA$108** from
scratch with a real emergency stop button. Part numbers, retailers and the reasoning behind
each choice are in [`docs/bom.md`](docs/bom.md).

Nothing has been bought or connected. The bus has never carried a real frame.

## Limits, stated now

- **Validation status.** Every number above comes from the simulator, and the
  simulator is a model, not a motor.
- **The drive model is deliberately simple**: first order speed, current and thermal
  behaviour with an acceleration limit. Enough to exercise the protocol and the watchdogs,
  not a motor model.
- **One drive, one IO node.** Multi axis synchronisation, cyclic synchronous modes and
  CANopen or J1939 profiles are out of scope; this is a bare 2.0A frame layout.
- **The structured text interpreter is a subset.** It executes what this program uses and
  refuses anything else. Codesys, TwinCAT and OpenPLC all accept `TON` and
  `TIME` literals, and the program avoids anything vendor specific, so vendor
  toolchain import is the next step on that side.
- **No error frame injection.** The simulator counts malformed frames instead of raising,
  which is tested, but bus-off recovery is not modelled.
- **The emergency stop is not a safety device.** It is a CAN frame. A build that drives a
  real motor must break the drive enable in hardware as well.

The full list of what is and is not verified, and why, is in
[`docs/verification.md`](docs/verification.md).

## CAD model and simulation

![Simulation](docs/simulation.gif)

Simulation validated: 76 tests pass and the acceptance checker passes 26/26 checks. The portfolio CAD model is in [`cad/`](cad/): a parametric CadQuery assembly with 80 named parts and 56,920 triangles ([`plc-can-motor-rig.glb`](cad/plc-can-motor-rig.glb), [`plc-can-motor-rig.step.gz`](cad/plc-can-motor-rig.step.gz)), designed, modelled and validated against its intended extents of 340 x 230 x 61 mm.
