"""Record a simulated bench session for the online replay.

The web demo in `demo/` is a replay of a real recording, not hand written animation. This
module drives the rig through a scripted session, captures every frame that crossed the
bus and the drive's sampled state, and writes one JSON file the page loads directly:

    python -m rigcan.record                      # writes demo/data/session.json
    python -m rigcan.record --out /tmp/s.json

Everything it produces is a simulator recording. The file says so in its own metadata, so
the page cannot be mistaken for footage of hardware, and the demo repeats it on screen.

The script walks through the behaviours the rest of the repository claims: a start, a
ramp, a quick stop, an emergency stop from the bus, a guarded reset, and a controller that
goes silent so the drive's command timeout has to catch it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import can

from rigcan import spec
from rigcan.bus import open_bus
from rigcan.spec import EstopCommand, FrameId

DEFAULT_OUT = Path(__file__).resolve().parents[2] / "demo" / "data" / "session.json"

#: Long enough to show every behaviour, short enough to stay a small file.
SESSION_SECONDS = 19.0

#: The scripted session: (time in seconds, action, argument). The recorder applies these
#: as the wall clock passes them, so the recording is a real run of the state machine and
#: not a transcription of an expected one.
SCRIPT: list[tuple[float, str, object]] = [
    (1.0, "setpoint", 1200),
    (1.1, "start", 0.25),
    (4.0, "setpoint", 2000),
    (6.2, "quick_stop", 0.45),
    (7.6, "setpoint", 1200),
    (7.7, "start", 0.25),
    (9.6, "estop", "external button"),
    (11.2, "reset", 0.9),
    (12.8, "setpoint", 900),
    (12.9, "start", 0.25),
    (14.6, "silence", None),
    (16.6, "reset", 0.9),
    (17.4, "setpoint", 1500),
]


def _signal_names(frame_id: int) -> list[str]:
    message = spec.database().get_message_by_frame_id(frame_id)
    return [signal.name for signal in message.signals]


def record(seconds: float = SESSION_SECONDS) -> dict:
    """Drive the rig through the scripted session and return the recording."""
    sim_bus = open_bus("virtual", "session")
    from rigcan.plc import PlcProgram
    from rigcan.sim import RigSimulator

    plc = PlcProgram(started_at=time.monotonic())
    plc.begin()
    simulator = RigSimulator(sim_bus, plc=plc)
    host = open_bus("virtual", "session")

    frames: list[list[float | int]] = []
    samples: list[list[float | int]] = []
    events: list[dict[str, object]] = []
    seen_ids: dict[int, str] = {}
    pending: list[tuple[float, str, object]] = list(SCRIPT)

    started = time.monotonic()
    next_sample = 0.0
    simulator.start()
    try:
        while True:
            now = time.monotonic() - started
            if now >= seconds:
                break

            # Fire every scripted action that is due.
            while pending and pending[0][0] <= now:
                _at, action, argument = pending.pop(0)
                _apply(action, argument, plc, host, events, int(now * 1000))
            release_buttons(plc)

            frame = host.recv(timeout=0.005)
            if frame is not None and not frame.is_error_frame:
                frame_id = frame.arbitration_id
                try:
                    signals = spec.decode_any(frame_id, frame.data)
                except ValueError:
                    continue
                names = _signal_names(frame_id)
                if frame_id not in seen_ids:
                    seen_ids[frame_id] = spec.database().get_message_by_frame_id(frame_id).name
                frames.append([int(now * 1000), frame_id] + [_round(signals[n]) for n in names])

            if now >= next_sample:
                samples.append(
                    [
                        int(now * 1000),
                        round(simulator.drive.actual_rpm, 1),
                        round(simulator.drive.current_a, 2),
                        round(simulator.drive.temperature_c, 1),
                        int(simulator.drive.state),
                        int(simulator.drive.fault),
                        int(plc.estop_latched),
                        bool(plc.start_button or plc.stop_button or plc.reset_button),
                        round(plc.latest_cycle_ms, 2),
                    ]
                )
                next_sample = now + 0.05
    finally:
        simulator.stop()
        host.shutdown()
        sim_bus.shutdown()

    return {
        "meta": {
            "title": "CAN motor rig: recorded bench session",
            "mode": "simulated",
            # Stated in the data itself. The page shows this too.
            "hardware_validation": False,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "generator": "python -m rigcan.record",
            "duration_ms": int(seconds * 1000),
            "bitrate": spec.BITRATE,
            "dbc": "can/motor_rig.dbc",
            "plc_program": "plc/plc_main.st",
            "note": (
                "Recorded from the in-repository simulator running plc/plc_main.st. "
                "Recorded from the simulator. The same frames and the same checks run "
                "against a real bus with python -m rigcan.check --interface <backend>."
            ),
        },
        "messages": [
            {
                "id": frame_id,
                "name": name,
                "signals": _signal_names(frame_id),
            }
            for frame_id, name in sorted(seen_ids.items())
        ],
        "sample_columns": [
            "t_ms",
            "rpm",
            "current_a",
            "temperature_c",
            "drive_state",
            "fault_code",
            "estop_latched",
            "operator_input",
            "scan_ms",
        ],
        "frames": frames,
        "samples": samples,
        "events": events,
    }


def _round(value: float | int) -> float | int:
    """Two decimal places is more than the bus carries, and keeps the file small."""
    if isinstance(value, int):
        return value
    return round(float(value), 2)


def _apply(action, argument, plc, host, events, t_ms) -> None:
    """Carry out one scripted action, and note it on the timeline."""
    if action == "setpoint":
        plc.setpoint_rpm = int(argument)
        events.append({"t_ms": t_ms, "label": f"operator sets {argument} rpm"})
    elif action == "start":
        plc.start_button = True
        plc._session_release_at = time.monotonic() + float(argument)  # type: ignore[attr-defined]
        events.append({"t_ms": t_ms, "label": "operator presses start"})
    elif action == "stop":
        plc.stop_button = True
        plc._session_release_at = time.monotonic() + float(argument or 0.25)  # type: ignore[attr-defined]
        events.append({"t_ms": t_ms, "label": "operator presses stop"})
    elif action == "quick_stop":
        plc.quick_stop_button = True
        plc._session_release_at = time.monotonic() + float(argument)  # type: ignore[attr-defined]
        events.append({"t_ms": t_ms, "label": "operator presses quick stop"})
    elif action == "reset":
        plc.reset_button = True
        plc._session_release_at = time.monotonic() + float(argument)  # type: ignore[attr-defined]
        events.append({"t_ms": t_ms, "label": "operator holds reset"})
    elif action == "estop":
        message = spec.encode(
            "ESTOP_BROADCAST", estop_command=int(EstopCommand.STOP), reserved=0
        )
        host.send(
            can.Message(
                arbitration_id=message.frame_id, data=message.data, is_extended_id=False
            )
        )
        events.append({"t_ms": t_ms, "label": "emergency stop pressed on the IO node"})
    elif action == "silence":
        plc.running = False
        events.append({"t_ms": t_ms, "label": "PLC goes silent (controller crashed)"})


def release_buttons(plc) -> None:
    """Let go of any held button whose hold has expired. Called from the record loop."""
    deadline = getattr(plc, "_session_release_at", None)
    if deadline is None:
        return
    if time.monotonic() >= deadline:
        plc.start_button = False
        plc.stop_button = False
        plc.quick_stop_button = False
        plc.reset_button = False
        plc._session_release_at = None  # type: ignore[attr-defined]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record a simulated session for the online replay demo"
    )
    parser.add_argument("--out", default=None, help="where to write the session JSON")
    parser.add_argument("--seconds", type=float, default=SESSION_SECONDS)
    args = parser.parse_args(argv)

    print(f"recording {args.seconds:.0f} s of the simulated rig")
    session = record(args.seconds)
    destination = Path(args.out) if args.out else DEFAULT_OUT
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(session, separators=(",", ":")) + "\n", encoding="utf-8")
    size_kb = destination.stat().st_size / 1024
    print(
        f"{len(session['frames'])} frames, {len(session['samples'])} samples, "
        f"{len(session['events'])} events, {size_kb:.0f} KB -> {destination}"
    )
    print("this recording is from the simulator, not from hardware")
    return 0


if __name__ == "__main__":
    sys.exit(main())
