# Bench procedure

The sequence to follow when the parts from `docs/bom.md` arrive. Work top to bottom. Each
stage says what you should see, and the tool checks most of it for you.

Budget about **two hours** for a first build, most of it wiring.

> Nothing in this repository has been through this procedure yet. Until someone runs it and
> commits the results file, every claim about hardware is unverified, and the README says so.

## Before you start

- [ ] Parts from `docs/bom.md` on the bench.
- [ ] `python -m venv .venv`, activate it, `pip install -r requirements.txt`.
- [ ] `python -m pytest` passes (76 tests, simulator based needed).
- [ ] `python -m rigcan.bench --profile loopback` passes, so you know the tooling works
      before you blame the wiring.

---

## Stage 1: build the bus, unpowered (20 min)

- [ ] Wire CAN_H, CAN_L and ground between all nodes as drawn in `docs/wiring.md`.
- [ ] Fit **two** 120 ohm resistors, one at each physical end of the bus.
- [ ] Check every module's onboard terminator jumper. If a module has one fitted and it is
      not at an end, disable it.
- [ ] **Power nothing yet.**

Meter across CAN_H and CAN_L with the bus unpowered:

- [ ] Reads **55 to 65 ohm**. Two terminators in parallel is 60.
  - 120 ohm: one terminator missing.
  - ~40 ohm: three terminators, or a module jumper left on.
  - Open: no terminators, or a broken wire.

Write the number down; you will pass it to the tool in stage 5.

## Stage 2: one node at a time (30 min)

Power one node at a time, never all three at once on a first build.

- [ ] PLC node only. Flash the firmware, open a serial console, confirm it boots and
      prints its node id.
- [ ] Drive node only. Same.
- [ ] IO node only. Press the stop button; the console must report `estop_active`.

A node that does not boot alone will not boot in a group, and debugging three at once is
three times the work.

## Stage 3: the adapter (10 min)

- [ ] Plug the USB to CAN adapter into the PC and find its channel name.

  ```bash
  # Linux, SocketCAN
  sudo ip link set can0 up type can bitrate 250000
  # Windows with a PEAK adapter
  python -c "import can; print(can.detect_available_configs())"
  ```

- [ ] Confirm **250 kbit/s**. At the wrong bitrate you get errors that look like dead nodes.

## Stage 4: all three nodes (15 min)

- [ ] Power everything, adapter included.
- [ ] Every node's heartbeat LED or console line appears within a second of power up.

If the bus is silent here, the fault is almost always wiring or termination, not code. Go
back to stage 1 before changing any software.

## Stage 5: the commissioning run (20 min)

This is the point of the whole exercise: the same script that runs on a laptop, now on the
bus, with the measured termination included.

```bash
python -m rigcan.bench --profile hardware \
    --interface socketcan --channel can0 \
    --termination-ohms 60.2 \
    --json bench/results-hardware.json
```

On Windows with a PEAK adapter:

```bash
python -m rigcan.bench --profile hardware \
    --interface pcan --channel PCAN_USBBUS1 \
    --termination-ohms 60.2 \
    --json bench/results-hardware.json
```

What each step means when it fails:

| Step | A failure means |
| --- | --- |
| `transport opens` | Wrong interface name, or the adapter driver is missing |
| `termination` | Not attempted unless you pass the meter reading; check the stage 1 number |
| `every node answers` | A node is not powered, not flashed, or has a bad CAN_H/CAN_L pair |
| `status frames keep their periods` | A node is starved of CPU, or something else is on the bus |
| `bus load stays sane` | Retransmissions, almost always termination or bitrate |
| `PLC scan time` | The PLC firmware is doing too much per scan |
| `setpoint reaches the motor` | The PLC is not sending, or the drive is not accepting commands |
| `acceleration` / `stop` / `quick stop` | The drive's ramp constants differ from the documented ones |
| `a silent bus trips the drive` | The command timeout is not implemented or is too long |
| `heartbeat watchdog` | The watchdog is not armed, or arms on the wrong node id |
| `emergency stop latches` | The stop does not latch, which is the one failure not to accept |
| `reset needs the guard byte` | A reset without magic 0x5A cleared a fault |
| `overtemperature` | Needs a heat source; the tool reports it not run rather than guessing |
| `acceptance suite` | Run `python -m rigcan.check --interface ...` on its own for the detail |

## Stage 6: physical safety checks (10 min)

These are the ones no script can do for you.

- [ ] Press the emergency stop while the drive is at speed. It must stop and **stay**
      stopped when released.
- [ ] Unplug the PLC's CAN cable while running. The drive must stop within about a second.
- [ ] Hold reset for a fraction of a second. Nothing must clear.
- [ ] Hold reset properly. The fault clears and the drive can run again.
- [ ] Power cycle the IO node with the button pressed. On restart the stop must still be
      latched, not forgotten.

## Stage 7: record the outcome (5 min)

- [ ] Commit `bench/results-hardware.json` as it came out, **including any failures**.
- [ ] Update the status table in the README: which steps passed, and the date.
- [ ] If something failed and you fixed it, note what the cause was. A results file with a
      clean sweep and no story is less useful than one that says what broke.

## If it does not work

In order of likelihood:

1. **Termination.** Missing, doubled, or a module jumper. Re-meter.
2. **Bitrate.** 250 kbit/s everywhere, including the adapter.
3. **Ground.** Nodes powered from different supplies with no common 0 V.
4. **The 5 V transceiver on a 3.3 V rail.** See `docs/bom.md`.
5. **Crystal mismatch.** 8 MHz vs 16 MHz MCP2515 changes the bit timing registers.
6. **Then, and only then, the software.**

A bench that fails on the first attempt is normal. The value of the loopback mode is that
you already know the software works before you touch a wire.
