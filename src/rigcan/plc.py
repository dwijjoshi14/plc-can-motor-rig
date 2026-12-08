"""The PLC as a bus participant.

`PlcProgram` is the structured text wrapped in the frame handling around it: it decodes
what arrived with the DBC, decides the next scan from that, and encodes the frames a real
PLC would send on the same 100 ms and 500 ms cadences the protocol document lists.

The logic under test is `plc/plc_main.st`. Everything in this file is plumbing, which is
why none of the acceptance checks care about it: the checker only sees frames.
"""
from __future__ import annotations

import argparse
import time
from dataclasses import dataclass, field

import can

from rigcan import spec, st
from rigcan.bus import describe, open_bus
from rigcan.spec import DriveState, FaultCode, FrameId, NodeState


@dataclass
class PlcProgram:
    """One PLC on the bus, running the structured text program once per scan."""

    node_id: int = int(spec.NodeId.PLC)
    drive_node: int = int(spec.NodeId.DRIVE)
    scan_s: float = st.SCAN_S
    heartbeat_period: float = spec.HEARTBEAT_PERIOD
    command_period: float = 0.1
    status_period: float = spec.PLC_STATUS_PERIOD

    #: What the operator is asking for. A bench stand-in for the HMI buttons and setpoint.
    #: The buttons are maintained, which is how a physical button behaves: the program
    #: sees them held for as long as a person holds them, and the reset's guard window is
    #: measured on exactly that.
    setpoint_rpm: int = 0
    reverse: bool = False
    start_button: bool = False
    stop_button: bool = False
    reset_button: bool = False
    quick_stop_button: bool = False

    #: Read off the bus. `drive_seen` is what tells the PLC a drive exists at all.
    drive_seen: bool = False
    drive_fault: int = int(FaultCode.NONE)
    drive_state: int = int(DriveState.STOPPED)
    drive_temp_c: int = 32
    estop_latched: bool = False
    guard_closed: bool = True

    started_at: float = 0.0
    #: A PLC that is powered but not in RUN. Nothing is emitted and nothing is decided,
    #: which is the failure the drive's command timeout exists to survive.
    running: bool = False
    scan_count: int = 0
    latest_cycle_ms: float = 0.0
    rx_errors: int = 0
    _program: st.StructuredTextPlc = field(default_factory=st.StructuredTextPlc, repr=False)
    _next_heartbeat: float = 0.0
    _next_command: float = 0.0
    _next_status: float = 0.0
    _heartbeat_on: bool = False
    _last_command: tuple | None = None

    # ---- inputs -------------------------------------------------------------

    def on_frame(self, frame: can.Message) -> None:
        if frame.is_error_frame:
            return
        try:
            self._apply(frame)
        except (ValueError, KeyError):
            # a malformed frame must not stop the controller
            self.rx_errors += 1

    def begin(self) -> None:
        """Start a fresh observation of the bus, keeping the program running.

        The drive is treated as unseen again until it speaks, and the operator's requests
        are cleared. The program itself is not replaced: the simulator holds a reference to
        this object and is calling into it every scan, so swapping the program underneath
        would leave the two out of step. A repeated acceptance run on one bench therefore
        starts from the same view as the first.
        """
        self.drive_seen = False
        self.drive_fault = int(FaultCode.NONE)
        self.drive_state = int(DriveState.STOPPED)
        self.estop_latched = False
        self.start_button = False
        self.stop_button = False
        self.reset_button = False
        self.quick_stop_button = False
        self._last_command = None
        self.running = True

    def _apply(self, frame: can.Message) -> None:
        frame_id = frame.arbitration_id
        if frame_id == FrameId.ESTOP_BROADCAST:
            command = int(spec.decode("ESTOP_BROADCAST", frame.data)["estop_command"])
            if command == int(spec.EstopCommand.STOP):
                self.estop_latched = True
        elif frame_id == FrameId.DRIVE_STATUS:
            signals = spec.decode("DRIVE_STATUS", frame.data)
            self.drive_seen = True
            self.drive_fault = int(signals["fault_code"])
            self.drive_state = int(signals["drive_state"])
            self.drive_temp_c = int(signals["drive_temperature_c"])
        elif frame_id == FrameId.IO_STATUS:
            signals = spec.decode("IO_STATUS", frame.data)
            self.guard_closed = bool(signals["guard_closed"])

    def inputs(self, now: float) -> st.PlcInput:
        """Builds one scan's inputs from the bus state and the operator's controls."""
        latched = self.drive_state in (
            int(DriveState.FAULT),
            int(DriveState.COAST),
            int(DriveState.SAFE_STOP),
        )
        return st.PlcInput(
            heartbeat=self._heartbeat_on,
            estop_stop=self.estop_latched,
            estop_reset=False,
            drive_seen=self.drive_seen,
            drive_fault=self.drive_fault != int(FaultCode.NONE),
            drive_latched=latched,
            drive_temp=float(self.drive_temp_c),
            start_button=self.start_button,
            stop_button=self.stop_button,
            reset_button=self.reset_button,
            guard_closed=self.guard_closed,
            speed_setpoint=self.setpoint_rpm,
            reverse=self.reverse,
            quick_stop=self.quick_stop_button,
        )

    # ---- one scan -----------------------------------------------------------

    def step(self, now: float, dt: float) -> list[spec.Message]:
        """Advance the program one scan and return whatever has to go out this scan."""
        if not self.running:
            return []
        started = time.perf_counter()
        out = self._program.scan(self.inputs(now), dt)
        self.scan_count = (self.scan_count + 1) & 0xFFFF
        self.latest_cycle_ms = (time.perf_counter() - started) * 1000.0
        self._heartbeat_on = out.heartbeat

        frames: list[spec.Message] = []
        if out.estop_release:
            self.estop_latched = False
            frames.append(
                spec.encode(
                    "ESTOP_BROADCAST",
                    estop_command=int(spec.EstopCommand.RESET),
                    reserved=0,
                )
            )
        if out.reset_drive:
            frames.append(
                spec.encode(
                    "CMD_FAULT_RESET",
                    node_id=self.drive_node,
                    magic=spec.FAULT_RESET_MAGIC,
                    reserved=0,
                )
            )
        command = (out.speed_rpm, out.enable, out.reverse, out.quick_stop)
        if now >= self._next_command or command != self._last_command:
            frames.append(
                spec.encode(
                    "CMD_SPEED",
                    speed_rpm=int(out.speed_rpm),
                    enable=int(out.enable),
                    reverse=int(out.reverse),
                    quick_stop=int(out.quick_stop),
                    ramp_index=0,
                    reserved=0,
                )
            )
            self._next_command = now + self.command_period
            self._last_command = command
        if now >= self._next_heartbeat:
            frames.append(
                spec.encode(
                    "NODE_HEARTBEAT",
                    node_id=self.node_id,
                    node_state=int(self.node_state()),
                    uptime_s=int(now - self.started_at) & 0xFFFF,
                    reserved=0,
                )
            )
            self._next_heartbeat = now + self.heartbeat_period
        if now >= self._next_status:
            frames.append(
                spec.encode(
                    "PLC_STATUS",
                    scan_count=self.scan_count,
                    cycle_time_ms=round(min(self.latest_cycle_ms, 25.5), 1),
                    plc_state=int(self.node_state()),
                    active_faults=self.drive_fault,
                )
            )
            self._next_status = now + self.status_period
        return frames

    def node_state(self) -> NodeState:
        if self.estop_latched or self.drive_fault != int(FaultCode.NONE):
            return NodeState.FAULT
        if self.drive_seen:
            return NodeState.RUNNING
        return NodeState.READY

    # ---- operator calls -----------------------------------------------------

    # ---- operator controls --------------------------------------------------
    # Maintained, like real buttons: press sets, release clears. Tests and the checker
    # hold these for a measured time and then release them.

    def press_start(self) -> None:
        self.start_button = True

    def release_start(self) -> None:
        self.start_button = False

    def press_stop(self) -> None:
        self.stop_button = True
        self.setpoint_rpm = 0

    def release_stop(self) -> None:
        self.stop_button = False

    def press_quick_stop(self) -> None:
        self.quick_stop_button = True
        self.setpoint_rpm = 0

    def release_quick_stop(self) -> None:
        self.quick_stop_button = False

    def press_reset(self) -> None:
        self.reset_button = True

    def release_reset(self) -> None:
        self.reset_button = False


def send(bus: can.BusABC, messages: list[spec.Message]) -> None:
    for message in messages:
        bus.send(
            can.Message(
                arbitration_id=message.frame_id, data=message.data, is_extended_id=False
            )
        )


def main(argv: list[str] | None = None) -> int:
    """Run the PLC program against a bus, for watching a real bench or a simulator."""
    parser = argparse.ArgumentParser(description="Run the structured text PLC on a bus")
    parser.add_argument("--interface", default="virtual")
    parser.add_argument("--channel", default="rig")
    parser.add_argument("--seconds", type=float, default=0.0)
    parser.add_argument("--setpoint", type=int, default=0)
    parser.add_argument("--start", action="store_true", help="press start once the bus is up")
    args = parser.parse_args(argv)

    bus = open_bus(args.interface, args.channel)
    program = PlcProgram(setpoint_rpm=args.setpoint, started_at=time.monotonic())
    # begin() puts the program in RUN; start is the operator's button, not the lifecycle
    program.begin()
    if args.start:
        program.start_button = True
    print(f"PLC program on {describe(bus)}, setpoint {args.setpoint} rpm", flush=True)
    last = time.monotonic()
    deadline = last + args.seconds if args.seconds else None
    try:
        while deadline is None or time.monotonic() < deadline:
            now = time.monotonic()
            dt = now - last
            last = now
            while True:
                frame = bus.recv(timeout=0)
                if frame is None:
                    break
                program.on_frame(frame)
            send(bus, program.step(now, dt))
            time.sleep(st.SCAN_S)
    except KeyboardInterrupt:
        pass
    finally:
        bus.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
