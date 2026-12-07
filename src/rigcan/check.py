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
        if now >= self._next_keepalive:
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
        return self.results

    def _wait_fault_clear(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(self.poll)
            if self.latest_status is not None and int(self.latest_status["fault_code"]) == 0:
                return True
        return False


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
    args = parser.parse_args(argv)

    simulator = None
    sim_bus = None
    test_bus = None
    try:
        if args.simulate:
            # Two handles on purpose: on the virtual transport a handle never sees its
            # own transmissions, and sharing one makes the rig look dead.
            sim_bus = open_bus("virtual", args.channel)
            from rigcan.sim import RigSimulator

            simulator = RigSimulator(sim_bus).start()
            test_bus = open_bus("virtual", args.channel)
            target = f"simulated rig on {describe(test_bus)}"
        else:
            test_bus = open_bus(args.interface, args.channel)
            simulator = None
            target = f"rig on {describe(test_bus)}"

        print(f"checking the {target}, drive node {args.drive_node}")
        print()
        checker = Checker(bus=test_bus, drive_node=args.drive_node)
        return report(checker.run())
    finally:
        if simulator is not None:
            simulator.stop()
        for bus in (test_bus, sim_bus):
            if bus is not None:
                bus.shutdown()


if __name__ == "__main__":
    sys.exit(main())
