"""The simulated rig: a drive node, an I/O node and a PLC stand-in on one bus.

Run in a thread for tests and CI, or as a process to give a real bench something to talk
to before the PLC program exists. Timing comes from a monotonic clock so it behaves the
same on a slow runner as on a laptop.
"""
from __future__ import annotations

import threading
import time

import can

from rigcan import spec
from rigcan.bus import describe, open_bus
from rigcan.nodes import DriveNode, IoNode
from rigcan.spec import FrameId


class RigSimulator:
    """Drives the two nodes and answers frames like the real hardware will."""

    def __init__(
        self,
        bus: can.BusABC,
        drive: DriveNode | None = None,
        io: IoNode | None = None,
        tick: float = 0.01,
        plc_heartbeat: bool = True,
    ) -> None:
        self.bus = bus
        self.drive = drive or DriveNode()
        self.io = io or IoNode()
        self.tick = tick
        self.plc_heartbeat = plc_heartbeat
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.started_at = time.monotonic()
        self._next_drive_status = 0.0
        self._next_io_status = 0.0
        self._next_drive_heartbeat = 0.0
        self._next_io_heartbeat = 0.0
        self._next_plc_heartbeat = 0.0
        self._next_plc_status = 0.0
        self.scan_count = 0
        self.cycle_time_ms = 0.0
        #: Frames that did not decode. Counted rather than raised: a rig must not stop
        #: controlling a motor because one frame on the bus was malformed.
        self.rx_errors = 0

    # ---- lifecycle ----------------------------------------------------------

    def start(self) -> "RigSimulator":
        self._thread = threading.Thread(target=self._run, name="rig-sim", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "RigSimulator":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # ---- loop ---------------------------------------------------------------

    def _run(self) -> None:
        last = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            dt = now - last
            last = now
            self.step(now, dt)
            time.sleep(self.tick)

    def step(self, now: float, dt: float) -> None:
        """One scan: receive everything waiting, then emit whatever is due."""
        self._drain(now)
        self.drive.step(now, dt)
        self.io.step(now, dt)
        self.scan_count = (self.scan_count + 1) & 0xFFFF
        self.cycle_time_ms = min(25.5, dt * 1000.0)

        if now >= self._next_drive_status:
            self._send(self.drive.status_frame())
            self._next_drive_status = now + spec.DRIVE_STATUS_PERIOD
        if now >= self._next_io_status:
            self._send(self.io.status_frame())
            self._next_io_status = now + spec.IO_STATUS_PERIOD

        if now >= self._next_drive_heartbeat:
            self._send(self.drive.heartbeat_frame(now))
            self._next_drive_heartbeat = now + spec.HEARTBEAT_PERIOD
        if now >= self._next_io_heartbeat:
            self._send(self.io.heartbeat_frame(now))
            self._next_io_heartbeat = now + spec.HEARTBEAT_PERIOD

        if self.plc_heartbeat and now >= self._next_plc_heartbeat:
            self._send(
                spec.encode(
                    "NODE_HEARTBEAT",
                    node_id=int(spec.NodeId.PLC),
                    node_state=int(spec.NodeState.RUNNING),
                    uptime_s=int(now - self.started_at) & 0xFFFF,
                    reserved=0,
                )
            )
            self._next_plc_heartbeat = now + spec.HEARTBEAT_PERIOD
        if now >= self._next_plc_status:
            self._send(
                spec.encode(
                    "PLC_STATUS",
                    scan_count=self.scan_count,
                    cycle_time_ms=round(self.cycle_time_ms, 1),
                    plc_state=int(spec.NodeState.RUNNING),
                    active_faults=0,
                )
            )
            self._next_plc_status = now + spec.PLC_STATUS_PERIOD

    def _drain(self, now: float) -> None:
        while True:
            frame = self.bus.recv(timeout=0)
            if frame is None:
                return
            self.handle(frame, now)

    def handle(self, frame: can.Message, now: float) -> None:
        """Apply one received frame. Unknown identifiers are ignored, as on real hardware."""
        if frame.is_error_frame:
            return
        try:
            self._dispatch(frame, now)
        except (ValueError, KeyError):
            # wrong DLC or a signal outside the DBC range
            self.rx_errors += 1

    def _dispatch(self, frame: can.Message, now: float) -> None:
        frame_id = frame.arbitration_id
        data = bytes(frame.data)

        if frame_id == FrameId.CMD_SPEED:
            signals = spec.decode("CMD_SPEED", data)
            self.drive.on_speed_command(
                now,
                speed_rpm=int(signals["speed_rpm"]),
                enable=bool(signals["enable"]),
                reverse=bool(signals["reverse"]),
                quick_stop=bool(signals["quick_stop"]),
            )
        elif frame_id == FrameId.NODE_HEARTBEAT:
            signals = spec.decode("NODE_HEARTBEAT", data)
            self.drive.on_heartbeat(
                now, node_id=int(signals["node_id"]), node_state=int(signals["node_state"])
            )
        elif frame_id == FrameId.CMD_FAULT_RESET:
            signals = spec.decode("CMD_FAULT_RESET", data)
            if int(signals["node_id"]) == self.drive.node_id:
                self.drive.on_fault_reset(now, int(signals["magic"]))
        elif frame_id == FrameId.ESTOP_BROADCAST:
            signals = spec.decode("ESTOP_BROADCAST", data)
            command = int(signals["estop_command"])
            self.drive.on_estop(now, command)
            self.io.estop_active = command == int(spec.EstopCommand.STOP)

    def _send(self, message: spec.Message) -> None:
        self.bus.send(
            can.Message(
                arbitration_id=message.frame_id,
                data=message.data,
                is_extended_id=False,
            )
        )


def main() -> int:
    """Run the simulated nodes against a bus until interrupted."""
    import argparse

    parser = argparse.ArgumentParser(description="Simulated drive and IO nodes")
    parser.add_argument("--interface", default="virtual")
    parser.add_argument("--channel", default="rig")
    parser.add_argument(
        "--no-plc-heartbeat",
        action="store_true",
        help="stay quiet as the PLC, to watch the drive's heartbeat watchdog trip",
    )
    parser.add_argument("--seconds", type=float, default=0.0, help="run time, 0 is forever")
    args = parser.parse_args()

    bus = open_bus(args.interface, args.channel)
    simulator = RigSimulator(bus, plc_heartbeat=not args.no_plc_heartbeat).start()
    print(f"simulated nodes on {describe(bus)}", flush=True)
    try:
        if args.seconds:
            time.sleep(args.seconds)
        else:
            while True:
                time.sleep(0.5)
                print(
                    f"drive {simulator.drive.state.name:9s} "
                    f"{simulator.drive.actual_rpm:7.0f} rpm  "
                    f"fault {simulator.drive.fault.name}",
                    flush=True,
                )
    except KeyboardInterrupt:
        pass
    finally:
        simulator.stop()
        bus.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
