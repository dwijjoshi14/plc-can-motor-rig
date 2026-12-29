"""Acceptance checks for the rig.

This script is the point of the project. It runs against the simulator in CI, and the
same script runs against the real bench with `--interface` and `--channel`, so the thing
that is verified today is the thing that will be run when the hardware arrives. If a
check fails on the bench, the failure names the behaviour that is wrong.

Each check is small and independent, prints what it observed, and the process exits non
zero if anything failed.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field

import can

from rigcan import spec
from rigcan.bus import describe, open_bus
from rigcan.nodes import DriveNode
from rigcan.spec import DriveState, EstopCommand, FaultCode, FrameId

DEFAULT_DRIVE_NODE = int(spec.NodeId.DRIVE)


@dataclass
class Result:
    name: str
    passed: bool
    detail: str


@dataclass
class Checker:
    """Drives the rig through its behaviours and records what happened."""

    bus: can.BusABC
    drive_node: int = DEFAULT_DRIVE_NODE
    poll: float = 0.02
    keepalive_period: float = 0.1
    results: list[Result] = field(default_factory=list)
    latest_status: dict[str, float | int] | None = None
    heartbeats: dict[int, dict[str, float | int]] = field(default_factory=dict)
    io_status: dict[str, float | int] | None = None
    drive_status_frames: int = 0
    _command = (0, 0, 0, 0)  # speed, enable, reverse, quick_stop
    _next_keepalive = 0.0
    #: The PLC program sharing this process with the simulated nodes. When set, the
    #: checks drive it through its operator inputs rather than sending commands directly,
    #: which is what a bench session does with buttons and a setpoint.
    _plc: object | None = None
    #: When the PLC program is in control, the host stops sending anything. Its keep alive
    #: would otherwise fight the program for the drive and the run would test nothing.
    _silent: bool = False

    # ---- plumbing -----------------------------------------------------------

    def send_speed(self, speed_rpm: int, enable: bool = True, reverse: bool = False,
                   quick_stop: bool = False) -> None:
        self._command = (speed_rpm, int(enable), int(reverse), int(quick_stop))
        self._send_speed_now()

    def _send_speed_now(self) -> None:
        speed_rpm, enable, reverse, quick_stop = self._command
        message = spec.encode(
            "CMD_SPEED",
            speed_rpm=int(speed_rpm),
            enable=int(enable),
            reverse=int(reverse),
            quick_stop=int(quick_stop),
            ramp_index=0,
            reserved=0,
        )
        self.bus.send(
            can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False)
        )
        self._next_keepalive = time.monotonic() + self.keepalive_period

    def send_estop(self, command: EstopCommand) -> None:
        message = spec.encode(
            "ESTOP_BROADCAST", estop_command=int(command), reserved=0
        )
        self.bus.send(
            can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False)
        )

    def send_reset(self, magic: int = spec.FAULT_RESET_MAGIC) -> None:
        message = spec.encode(
            "CMD_FAULT_RESET", node_id=self.drive_node, magic=int(magic), reserved=0
        )
        self.bus.send(
            can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False)
        )

    def pump(self, timeout: float) -> None:
        """Read what is waiting and re-send the speed command as a keep alive."""
        now = time.monotonic()
        if not self._silent and now >= self._next_keepalive:
            self._send_speed_now()
        frame = self.bus.recv(timeout=timeout)
        if frame is None or frame.is_error_frame:
            return
        try:
            if frame.arbitration_id == FrameId.DRIVE_STATUS:
                self.latest_status = spec.decode("DRIVE_STATUS", frame.data)
                self.drive_status_frames += 1
            elif frame.arbitration_id == FrameId.IO_STATUS:
                self.io_status = spec.decode("IO_STATUS", frame.data)
            elif frame.arbitration_id == FrameId.NODE_HEARTBEAT:
                signals = spec.decode("NODE_HEARTBEAT", frame.data)
                self.heartbeats[int(signals["node_id"])] = signals
        except (ValueError, KeyError):
            # a malformed frame is not a reason to stop checking
            return

    def wait_for(self, predicate, timeout: float, description: str) -> tuple[bool, str]:
        """Poll until the predicate holds, keeping the drive alive meanwhile."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(self.poll)
            if predicate():
                return True, description
        return False, f"timed out after {timeout:.1f} s waiting for {description}"

    def record(self, name: str, outcome: tuple[bool, str]) -> None:
        passed, detail = outcome
        self.results.append(Result(name=name, passed=passed, detail=detail))

    def check(self, name: str, predicate, timeout: float, description: str) -> None:
        self.record(name, self.wait_for(predicate, timeout, description))

    # ---- operator calls on the PLC under test ------------------------------

    @property
    def plc(self):
        """The PLC program on the bus, which is the structured text from plc/plc_main.st."""
        if self._plc is None:
            raise RuntimeError("this check needs the PLC program on the bus")
        return self._plc

    def plcc(self, method: str, *args) -> None:
        getattr(self.plc, method)(*args)

    def press(self, button: str, hold: float = 0.3) -> None:
        """Hold a control for a while, then release it, pumping the bus meanwhile.

        A bench operator holds a button for a fraction of a second, and the reset's guard
        window is measured on that hold, so the hold itself has to be real time here.
        """
        setattr(self.plc, button, True)
        deadline = time.monotonic() + hold
        while time.monotonic() < deadline:
            self.pump(self.poll)
        setattr(self.plc, button, False)
        self.pump(self.poll)

    # ---- the checks --------------------------------------------------------

    def run(self) -> list[Result]:
        self.check(
            "heartbeat from the PLC",
            lambda: int(spec.NodeId.PLC) in self.heartbeats,
            2.0,
            "a NODE_HEARTBEAT from node 1",
        )
        self.check(
            "heartbeat from the drive",
            lambda: self.drive_node in self.heartbeats,
            2.0,
            "a NODE_HEARTBEAT from node 2",
        )
        self.check(
            "drive status stream",
            lambda: self.latest_status is not None and self.drive_status_frames >= 3,
            2.0,
            "three DRIVE_STATUS frames",
        )
        self.check(
            "heartbeat from the IO node",
            lambda: int(spec.NodeId.IO) in self.heartbeats and self.io_status is not None,
            2.0,
            "a heartbeat and an IO_STATUS from node 3",
        )

        self.record(
            "fault free at start",
            (
                (self.latest_status is not None and int(self.latest_status["fault_code"]) == 0),
                f"fault code {self.latest_status['fault_code'] if self.latest_status else 'none'}",
            ),
        )

        self.send_speed(1200)
        self.check(
            "speed command is followed",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"]) - 1200) <= 30,
            6.0,
            "actual speed within 30 rpm of a 1200 rpm demand",
        )

        self.send_speed(1200, reverse=True)
        self.check(
            "reverse direction",
            lambda: self.latest_status is not None
            and float(self.latest_status["actual_rpm"]) <= -1100,
            6.0,
            "actual speed at or below -1100 rpm",
        )

        self.send_speed(0, quick_stop=True)
        self.check(
            "quick stop reaches zero",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"])) <= 10,
            4.0,
            "speed within 10 rpm of zero",
        )

        # Stop sending entirely. A PLC that dies must not leave the motor turning.
        silence_started = time.monotonic()
        while time.monotonic() - silence_started < spec.COMMAND_TIMEOUT + 1.0:
            frame = self.bus.recv(timeout=self.poll)
            if frame is not None and not frame.is_error_frame:
                try:
                    if frame.arbitration_id == FrameId.DRIVE_STATUS:
                        self.latest_status = spec.decode("DRIVE_STATUS", frame.data)
                except (ValueError, KeyError):
                    pass
        self.record(
            "command timeout trips the drive",
            (
                self.latest_status is not None
                and int(self.latest_status["fault_code"]) == int(FaultCode.COMMAND_TIMEOUT),
                f"fault code {self.latest_status['fault_code'] if self.latest_status else 'none'}, "
                f"expected {int(FaultCode.COMMAND_TIMEOUT)}",
            ),
        )

        # A reset with the wrong guard byte must be ignored.
        self.send_reset(magic=0x00)
        cleared_with_wrong_magic = self._wait_fault_clear(0.6)
        self.record(
            "wrong reset magic is ignored",
            (
                not cleared_with_wrong_magic,
                "fault stayed latched" if not cleared_with_wrong_magic else "fault cleared anyway",
            ),
        )

        self.send_speed(0)
        self.send_reset()
        self.record(
            "guarded reset clears the fault",
            self.wait_for(
                lambda: self.latest_status is not None
                and int(self.latest_status["fault_code"]) == 0,
                2.0,
                "fault code 0",
            ),
        )

        self.send_estop(EstopCommand.STOP)
        self.check(
            "emergency stop latches",
            lambda: self.latest_status is not None
            and int(self.latest_status["fault_code"]) == int(FaultCode.ESTOP),
            2.0,
            f"fault code {int(FaultCode.ESTOP)}",
        )
        self.check(
            "the IO node reports the stop button",
            lambda: self.io_status is not None and int(self.io_status["estop_active"]) == 1,
            2.0,
            "estop_active set on the IO node",
        )

        self.send_estop(EstopCommand.RESET)
        self.record(
            "estop reset restores service",
            self.wait_for(
                lambda: self.latest_status is not None
                and int(self.latest_status["fault_code"]) == 0,
                2.0,
                "fault code 0 after an estop reset",
            ),
        )

        self.send_speed(600)
        self.check(
            "the rig runs again after a reset",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"]) - 600) <= 40,
            6.0,
            "actual speed close to 600 rpm",
        )
        self.send_speed(0, quick_stop=True)
        return list(self.results)

    def _wait_fault_clear(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(self.poll)
            if self.latest_status is not None and int(self.latest_status["fault_code"]) == 0:
                return True
        return False

    # ---- stage 2: the same rig, driven through the PLC program ---------------

    def run_plc(self) -> list[Result]:
        """Prove the PLC program can start, run and protect the motor on the bus.

        Same bus, same drive model, same checker as stage 1. The only difference is that
        commands come from the structured text program through its operator inputs, so a
        pass here means the program in `plc/plc_main.st` actually controls something.
        """
        start = self._phase_start()
        # From here the program is the only controller on the bus.
        self._silent = True
        # A fresh view of the bus, so a repeated run on one bench starts where the first
        # run did instead of inheriting the last run's state.
        self.plcc("begin")
        self.plc.stop_requested = False
        self.plc.quick_stop_requested = False
        cleared = self._wait_fault_clear(2.0)
        self.record(
            "the rig starts idle and fault free for the PLC phase",
            (
                cleared,
                "no latched fault when the program takes over" if cleared
                else "a fault was still latched when the program took over",
            ),
        )
        self.check(
            "the PLC program is talking",
            lambda: int(spec.NodeId.PLC) in self.heartbeats,
            2.0,
            "a NODE_HEARTBEAT from the running program",
        )
        self.check(
            "the drive is idle before the operator does anything",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"])) <= 5
            and int(self.latest_status["fault_code"]) == 0,
            4.0,
            "zero speed and no fault before the program drives it",
        )

        self.plc.setpoint_rpm = 1200
        self.press("start_button")
        self.check(
            "PLC: start runs the motor at the setpoint",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"]) - 1200) <= 30,
            8.0,
            "actual speed within 30 rpm of 1200 through the program's latch",
        )

        self.press("stop_button")
        self.check(
            "PLC: stop ramps the motor down",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"])) <= 10,
            6.0,
            "speed within 10 rpm of zero after a stop",
        )

        self.plc.setpoint_rpm = 900
        self.press("start_button")
        self.check(
            "PLC: the motor runs again after a stop",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"]) - 900) <= 30,
            8.0,
            "actual speed within 30 rpm of 900",
        )

        # An emergency stop from any node has to reach the drive and latch there.
        self.send_estop(EstopCommand.STOP)
        self.check(
            "PLC: an e-stop latches the drive",
            lambda: self.latest_status is not None
            and int(self.latest_status["fault_code"]) == int(FaultCode.ESTOP),
            2.0,
            f"drive fault {int(FaultCode.ESTOP)}",
        )
        self.record(
            "PLC: a latched e-stop keeps the motor stopped",
            self.wait_for(
                lambda: self.latest_status is not None
                and abs(float(self.latest_status["actual_rpm"])) <= 5,
                2.0,
                "zero speed while the fault is latched",
            ),
        )

        # The operator holds reset for longer than the program's guard window, and the
        # program releases the e-stop itself, so the motor can come back without a second
        # tool. A shorter press must not clear anything, and that is checked below.
        self.press("reset_button", hold=0.15)
        premature = self._wait_fault_clear(0.4)
        self.record(
            "PLC: a short press does not clear a latched e-stop",
            (not premature, "fault stayed latched" if not premature else "cleared too early"),
        )
        self.press("reset_button", hold=0.8)
        cleared = self.wait_for(
            lambda: self.latest_status is not None
            and int(self.latest_status["fault_code"]) == 0,
            3.0,
            "drive fault code 0 after the program's reset sequence",
        )
        self.record("PLC: the program's reset clears the fault", cleared)

        self.plc.setpoint_rpm = 600
        self.press("start_button")
        self.check(
            "PLC: the rig runs again after the program reset",
            lambda: self.latest_status is not None
            and abs(float(self.latest_status["actual_rpm"]) - 600) <= 30,
            8.0,
            "actual speed within 30 rpm of 600",
        )
        self.press("stop_button")
        self._silent = False
        # only the checks this phase added, so the two phases can be concatenated
        return list(self.results)[start:]

    def _phase_start(self) -> int:
        return len(self.results)


def report(results: list[Result]) -> int:
    width = max(len(result.name) for result in results) + 2
    failures = 0
    for result in results:
        mark = "PASS" if result.passed else "FAIL"
        if not result.passed:
            failures += 1
        print(f"{mark}  {result.name:<{width}} {result.detail}")
    print()
    print(f"{len(results) - failures} of {len(results)} checks passed")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the rig acceptance checks")
    parser.add_argument("--interface", default="virtual")
    parser.add_argument("--channel", default="rig")
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="start the simulated drive and IO nodes in this process first",
    )
    parser.add_argument("--drive-node", type=int, default=DEFAULT_DRIVE_NODE)
    parser.add_argument(
        "--plc",
        action="store_true",
        help="drive the rig through the structured text PLC program, not directly",
    )
    args = parser.parse_args(argv)

    simulator = None
    sim_bus = None
    test_bus = None
    plc = None
    try:
        if args.simulate:
            # Two handles on purpose: on the virtual transport a handle never sees its
            # own transmissions, and sharing one makes the rig look dead.
            sim_bus = open_bus("virtual", args.channel)
            from rigcan.sim import RigSimulator

            if args.plc:
                from rigcan.plc import PlcProgram

                # the program runs on the simulator's handle: it is a node on the bus
                plc = PlcProgram(started_at=time.monotonic())
            simulator = RigSimulator(sim_bus, plc=plc).start()
            test_bus = open_bus("virtual", args.channel)
            target = f"simulated rig on {describe(test_bus)}"
        else:
            test_bus = open_bus(args.interface, args.channel)
            simulator = None
            target = f"rig on {describe(test_bus)}"

        variant = "PLC program" if args.plc else "host commands"
        print(f"checking the {target}, drive node {args.drive_node}, driven by {variant}")
        print()
        checker = Checker(bus=test_bus, drive_node=args.drive_node, _plc=plc)
        # Each phase returns its own results: a checker that accumulated them would report
        # the first phase twice.
        results = checker.run()
        if args.plc:
            # The program is on the bus for both phases. Phase one sends commands from the
            # host and is the stage 1 procedure unchanged; phase two drives the same rig
            # through the program's own operator inputs.
            results = results + checker.run_plc()
        return report(results)
    finally:
        if simulator is not None:
            simulator.stop()
        for bus in (test_bus, sim_bus):
            if bus is not None:
                bus.shutdown()


if __name__ == "__main__":
    sys.exit(main())
