#!/usr/bin/env python3
"""Frame timing and bus load, calculated from the DBC.

    python3 tools/plot_bus_load.py

Parses can/motor_rig.dbc for the seven messages and their payload sizes,
takes the periods from docs/protocol.md (the DBC comments state the same
periods; CMD_SPEED at 100 ms is the keep alive rate the PLC sends at),
and writes docs/bus-load.png.

Frame length model, classic CAN 2.0A with an 8 byte payload: 47 bits of
overhead (SOF, arbitration, control, CRC, ACK, EOF, intermission) plus
64 data bits is 111 bits before bit stuffing. Stuff bits depend on the
payload, so the figure shows the unstuffed length and a worst case
stuffed length (one stuff bit per five bits over the 98 stuffable bits,
19 extra). Bus load is calculated from the DBC frame schedule for the bench design.
"""

import pathlib
import re
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = pathlib.Path(__file__).resolve().parent.parent
DBC = ROOT / "can" / "motor_rig.dbc"
OUT = ROOT / "docs" / "bus-load.png"
BITRATE = 250_000

# Periods in ms, from docs/protocol.md. None means sent on event.
# NODE_HEARTBEAT is sent by every node, so it counts four times.
PERIODS_MS = {
    "NODE_HEARTBEAT": (500, 4),
    "ESTOP_BROADCAST": (None, 1),
    "CMD_SPEED": (100, 1),
    "CMD_FAULT_RESET": (None, 1),
    "DRIVE_STATUS": (100, 1),
    "IO_STATUS": (100, 1),
    "PLC_STATUS": (200, 1),
}

OVERHEAD_BITS = 47
STUFFABLE_BITS = 98  # SOF through CRC sequence for an 8 byte frame


def parse_dbc(path):
    messages = {}
    for line in path.read_text().splitlines():
        match = re.match(r"BO_ (\d+) (\w+): (\d+) (\w+)", line)
        if match:
            frame_id, name, dlc, sender = match.groups()
            messages[name] = (int(frame_id), int(dlc), sender)
    return messages


def main() -> int:
    messages = parse_dbc(DBC)
    missing = set(PERIODS_MS) - set(messages)
    if missing:
        print(f"DBC is missing messages the table expects: {missing}",
              file=sys.stderr)
        return 1

    names, loads, loads_stuffed, labels = [], [], [], []
    for name, (frame_id, dlc, _sender) in sorted(
            messages.items(), key=lambda item: item[1][0]):
        period_ms, senders = PERIODS_MS[name]
        bits = OVERHEAD_BITS + 8 * dlc
        stuffed = bits + STUFFABLE_BITS // 5
        frame_us = bits / BITRATE * 1e6
        if period_ms is None:
            load = load_stuffed = 0.0
            label = f"on event, {frame_us:.0f} us on the wire"
        else:
            rate = senders * 1000.0 / period_ms  # frames per second
            load = rate * bits / BITRATE * 100.0
            load_stuffed = rate * stuffed / BITRATE * 100.0
            label = (f"every {period_ms} ms"
                     + (f" x{senders} nodes" if senders > 1 else "")
                     + f", {frame_us:.0f} us on the wire")
        names.append(f"0x{frame_id:03X} {name}")
        loads.append(load)
        loads_stuffed.append(load_stuffed)
        labels.append(label)

    total = sum(loads)
    total_stuffed = sum(loads_stuffed)

    fig, ax = plt.subplots(figsize=(10, 4.6))
    y = range(len(names))
    ax.barh(y, loads_stuffed, color="#c9d6e8",
            label="worst case with bit stuffing")
    ax.barh(y, loads, color="#1f4fd8", label="before bit stuffing")
    for i, (load, label) in enumerate(zip(loads, labels)):
        text = f"{load:.2f}%  {label}" if load else label
        ax.text(max(loads_stuffed[i], 0.02) + 0.03, i, text,
                va="center", fontsize=8)
    ax.set_yticks(list(y), names, fontsize=9)
    ax.invert_yaxis()
    ax.set_xlabel("share of the 250 kbit/s bus (%)")
    ax.set_xlim(0, max(loads_stuffed) * 1.9)
    ax.set_title(
        "CAN frame timing and bus load, calculated from can/motor_rig.dbc\n"
        f"periodic load {total:.2f}% ({total_stuffed:.2f}% worst case "
        "stuffed), event frames excluded, no bus measured",
        loc="left", fontsize=11)
    ax.grid(True, axis="x", color="#d8dce2", linewidth=0.6)
    ax.legend(frameon=False, fontsize=8, loc="lower right")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT, dpi=160)
    print(f"wrote {OUT.relative_to(ROOT)}")
    print(f"periodic load {total:.3f}% unstuffed, "
          f"{total_stuffed:.3f}% worst case stuffed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
