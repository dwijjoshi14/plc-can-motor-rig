# CAN protocol

Classic CAN 2.0A, eleven bit identifiers, 250 kbit/s, eight data bytes per frame. The
contract lives in [`can/motor_rig.dbc`](../can/motor_rig.dbc), which is the file a PLC
programming tool or a CAN analyser imports. Nothing in this repository restates the byte
layout: everything encodes and decodes through that file, so a message that is not in
the DBC cannot be sent or understood.

## Nodes

| Id | Node | Role |
| --- | --- | --- |
| 1 | PLC | Sends speed commands, supervises the drive |
| 2 | Drive | Follows speed commands, reports status, protects itself |
| 3 | IO | Emergency stop button, guard switch, relays |
| 4 | Host | Test tool, receives everything, sends nothing in normal operation |

## Identifiers and priority

Lower identifier wins arbitration, so the numbering is deliberate:

| Id | Message | Period | Sender |
| --- | --- | --- | --- |
| 0x010 | `NODE_HEARTBEAT` | 500 ms | every node |
| 0x020 | `ESTOP_BROADCAST` | on event | any node |
| 0x100 | `CMD_SPEED` | 100 ms | PLC |
| 0x101 | `CMD_FAULT_RESET` | on event | PLC |
| 0x180 | `DRIVE_STATUS` | 100 ms | drive |
| 0x200 | `IO_STATUS` | 100 ms | IO |
| 0x300 | `PLC_STATUS` | 200 ms | PLC |

The emergency stop sits at 0x020, above every command and status frame. A first draft
had it at 0x7FF, which is the lowest priority a standard frame can have, meaning a stop
button would queue behind telemetry. That is the wrong way round.

## Messages

Each row is one signal, with its bit position, length, scaling and range as encoded in
the DBC. All frames are little endian (Intel), which matches every tool in this stack.

### `CMD_SPEED`, 0x100, from the PLC

| Signal | Bits | Type | Scale | Meaning |
| --- | --- | --- | --- | --- |
| `speed_rpm` | 0 to 15 | signed | 1 rpm | Demand magnitude, -6000 to 6000 |
| `enable` | 16 | flag | | 0 stops, 1 runs |
| `reverse` | 17 | flag | | direction of rotation |
| `quick_stop` | 18 | flag | | decelerate at the fast rate |
| `ramp_index` | 24 to 31 | unsigned | | which accel profile to use |
| `reserved` | 32 to 63 | unsigned | | must stay 0 |

This frame is **also the keep alive**. If it stops arriving for one second the drive
stops on its own, which is the difference between a dead controller and a runaway motor.

### `DRIVE_STATUS`, 0x180, from the drive

| Signal | Bits | Type | Scale | Meaning |
| --- | --- | --- | --- | --- |
| `actual_rpm` | 0 to 15 | signed | 1 rpm | Measured speed |
| `motor_current_a` | 16 to 31 | unsigned | 0.01 A | Motor current |
| `drive_temperature_c` | 32 to 39 | signed | 1 C | Heatsink temperature |
| `drive_state` | 40 to 43 | unsigned | | 0 stopped, 1 running, 2 fault, 3 coast, 4 safe stop |
| `fault_code` | 48 to 63 | unsigned | | see below |

### `NODE_HEARTBEAT`, 0x010

`node_id` (8 bits), `node_state` (4 bits: 0 init, 1 ready, 2 running, 3 fault, 4 safe
stop), `uptime_s` (16 bits, wraps at 18 hours).

### `CMD_FAULT_RESET`, 0x101

`node_id` (8 bits) and `magic` (8 bits). The magic must be `0x5A`, so a stray frame
cannot clear a fault by accident.

### `IO_STATUS`, 0x200

`digital_inputs` (8 bits), `relays` (8 bits), `estop_active` (1 bit), `guard_closed`
(1 bit), `io_uptime_s` (16 bits).

### `PLC_STATUS`, 0x300

`scan_count` (16 bits), `cycle_time_ms` (8 bits, 0.1 ms scale), `plc_state` (4 bits),
`active_faults` (8 bits).

## Fault codes

| Code | Name | Cause |
| --- | --- | --- |
| 0 | none | |
| 1 | overcurrent | Reserved, the drive model does not simulate it |
| 2 | overtemperature | Heatsink above 95 C, usually a jammed load |
| 3 | command_timeout | No `CMD_SPEED` for one second |
| 4 | estop | `ESTOP_BROADCAST` with command 1 |
| 5 | heartbeat_lost | No PLC heartbeat for 1.5 s after one was seen |

## Safety behaviour, and why each part exists

Four independent mechanisms, in the order they act:

1. **Command timeout, 1 s.** Covers a controller that crashes, is unplugged, or whose
   cable is cut. This is the one that works even if the PLC never sent a heartbeat.
2. **Heartbeat watchdog, 1.5 s.** Arms when the first PLC heartbeat arrives, and only
   node 1 arms it. Covers a PLC that is alive enough to be on the bus but no longer
   running its program.
3. **Emergency stop, latched.** Any node may broadcast, and it drops the demand in the
   same frame. It latches, so releasing the button does not restart the motor.
4. **Guarded, conditional reset.** Requires the magic byte, requires the drive to be
   below its re-arm temperature (80 C after a 95 C trip), and requires a human decision
   to send it. A reset that succeeds while a fault condition is still present is the
   classic way to turn a fault into damage.

## PLC behaviour

The program is [`plc/plc_main.st`](../plc/plc_main.st). It is written for a 10 to 20 ms
cyclic task and owns four things: the heartbeat, the enable latch, the speed demand and
fault supervision.

**Start and stop.** The latch sets on a rising edge of start while the guard is closed,
and every stop condition is evaluated in the same scan, in this order: stop button, guard
open, drive fault, latched e-stop. Stop therefore always wins over start, and a start after
a fault needs both the operator and an accepted reset.

**Heartbeat.** 250 ms, not the 500 ms node period the DBC lists for `NODE_HEARTBEAT`. Half
the period means three drive watchdog windows (1.5 s) fit inside one second of PLC
latency, so a stalled scan trips the watchdog late rather than early. A PLC that is
powered but not in RUN sends nothing, which leaves the command timeout as the only
protection, and that is the case the stage 1 checks exercise.

**Reset, hold to confirm.** The reset needs the button held for 500 ms, a drive at or
below its 80 C re-arm temperature, and it emits exactly one `CMD_FAULT_RESET` and one
`ESTOP_BROADCAST` reset command. It does not repeat them while the button stays down. A
short bump clears nothing.

**What the program does not do.** It does not reimplement the drive's watchdogs. The drive
stops itself on a command timeout and on a lost heartbeat whether the program is correct
or not. The program is a second line of defence, not the only one.

## Wiring, for when the hardware arrives

Two wires plus a common ground: CAN_H and CAN_L, twisted pair, with 120 ohm termination
at both physical ends of the bus and nothing in the middle. A bench with two nodes needs
exactly two terminators. If the bus is short (under a metre) and the rate is 250 kbit/s,
this is forgiving, but a missing terminator shows up as intermittent frame errors that
look like software bugs.
