"""Bench commissioning: the stage 3 procedure, as a program.

This is the checklist from ``docs/bench-procedure.md`` turned into something that runs.
The same command, with the same expectations, works in two places:

    python -m rigcan.bench --profile loopback                    # simulator loopback
    python -m rigcan.bench --interface socketcan --channel can0   # the real bench

Every step declares what it needs. Steps marked ``hardware`` are physically impossible
without the bench: you cannot meter a termination resistor from software, and the tool says
so instead of pretending. In a loopback run those steps report ``not_run``, and the results
file records the environment that produced every line, so a reader can never mistake a
simulator pass for a hardware pass.

    python -m rigcan.bench --list                            # the procedure, then exit
    python -m rigcan.bench --profile loopback --json out.json

Exit status is non zero if any step that was actually attempted failed. A step that was not
attempted never fails the run, and never passes it either.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import can

from rigcan import spec
from rigcan.bus import describe, open_bus
from rigcan.spec import EstopCommand, FaultCode, FrameId

#: Where the results file goes when --json is not given.
DEFAULT_JSON = Path(__file__).resolve().parents[2] / "bench" / "results.json"

#: Documented expectations, taken from docs/protocol.md and the drive model. When a step
#: fails, the report prints the expected value next to the measured one.
EXPECT = {
    "drive_status_period_ms": 100.0,
    "io_status_period_ms": 100.0,
    "plc_status_period_ms": 200.0,
    # The drive accelerates and decelerates at different rates, which is normal for a
    # variable speed drive and is why they are two numbers here and not one.
    "accel_rpm_per_s": 1200.0,
    "decel_rpm_per_s": 1800.0,
    "quick_stop_rpm_per_s": 6000.0,
    "command_timeout_ms": spec.COMMAND_TIMEOUT * 1000.0,
    "heartbeat_timeout_ms": spec.HEARTBEAT_TIMEOUT * 1000.0,
    "reset_hold_ms": 500.0,
    "rearm_temperature_c": 80.0,
}

#: Tolerance on a measured period, because a bench is not a stopwatch.
PERIOD_TOLERANCE = 0.25
#: Tolerance on a measured rate. The status frame samples speed every 100 ms, and the
#: drive applies its limit per scan, so a few percent of slack is honest.
RATE_TOLERANCE = 0.15
#: A two node bus at 250 kbit/s should never come near this.
MAX_BUS_LOAD = 0.60

HARDWARE_STEPS = frozenset({"termination", "thermal"})


@dataclass
class StepResult:
    """One line of the commissioning record."""

    id: str
    title: str
    needs: str  # "link" for what software can prove, "hardware" for what it cannot
    status: str  # "pass", "fail", "not_run"
    detail: str
    expected: str = ""
    measurements: dict[str, float | int | str] = field(default_factory=dict)


@dataclass
class BenchReport:
    """Everything one commissioning run found, in the order it found it."""

    mode: str
    transport: str
    channel: str
    bitrate: int
    started_at: str
    steps: list[StepResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> list[StepResult]:
        return [step for step in self.steps if step.status == "pass"]

    @property
    def failed(self) -> list[StepResult]:
        return [step for step in self.steps if step.status == "fail"]

    @property
    def not_run(self) -> list[StepResult]:
        return [step for step in self.steps if step.status == "not_run"]

    def to_json(self) -> dict:
        return {
            "environment": {
                "mode": self.mode,
                "transport": self.transport,
                "channel": self.channel,
                "bitrate": self.bitrate,
                "started_at": self.started_at,
                "generator": "python -m rigcan.bench",
                # In the file itself, so a results file can never be misread as a
                # hardware session when it came from the simulator.
                "hardware_validation": self.mode == "hardware",
            },
            "summary": {
                "steps": len(self.steps),
                "passed": len(self.passed),
                "failed": len(self.failed),
                "not_run": len(self.not_run),
            },
            "steps": [asdict(step) for step in self.steps],
            "notes": self.notes,
        }


class Commissioning:
    """Runs the bench procedure against whatever bus it is given."""

    def __init__(
        self,
        bus: can.BusABC,
        mode: str,
        transport: str,
        channel: str,
        plc=None,
        simulator=None,
        drive_node: int = int(spec.NodeId.DRIVE),
        termination_ohms: float | None = None,
        poll: float = 0.02,
    ) -> None:
        self.bus = bus
        self.mode = mode
        self.transport = transport
        self.channel = channel
        self.plc = plc
        #: The in-process simulator, when there is one. Held only so the watchdog step can
        #: suppress its stand-in PLC heartbeat and let the drive's watchdog actually fire.
        self.simulator = simulator
        self.drive_node = drive_node
        self.termination_ohms = termination_ohms
        self.poll = poll
        self.report = BenchReport(
            mode=mode,
            transport=transport,
            channel=channel,
            bitrate=spec.BITRATE,
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self.latest_status: dict[str, float | int] | None = None
        self.heartbeats: dict[int, float] = {}
        self.rx_frames = 0
        self.rx_error_frames = 0
        #: Who owns the speed command. When the PLC program is driving, this side stays
        #: quiet: two controllers on one bus fight each other and the run measures nothing.
        #: Steps that test the drive's own guards take the bus back explicitly.
        self._host_commands = plc is None
        self._next_keepalive = 0.0
        self._command = (0, 0, 0, 0)

    # ---- plumbing -----------------------------------------------------------

    def _record(
        self,
        step_id: str,
        title: str,
        needs: str,
        status: str,
        detail: str,
        expected: str = "",
        **measurements: float | int | str,
    ) -> StepResult:
        result = StepResult(
            id=step_id,
            title=title,
            needs=needs,
            status=status,
            detail=detail,
            expected=expected,
            measurements=dict(measurements),
        )
        self.report.steps.append(result)
        return result

    def _take_bus(self) -> None:
        """Take ownership of the speed command for a step that tests the drive itself."""
        self._host_commands = True
        self._send_speed(0, enable=False)

    def _give_bus_back(self) -> None:
        """Hand the bus back to the PLC program and let its next scan take over."""
        self._host_commands = False

    def _pump(self, timeout: float) -> None:
        """Read one frame and keep this side's command alive when it owns the bus."""
        now = time.monotonic()
        if self._host_commands and now >= self._next_keepalive:
            self._send_speed_now()
        frame = self.bus.recv(timeout=timeout)
        if frame is None:
            return
        if frame.is_error_frame:
            self.rx_error_frames += 1
            return
        self.rx_frames += 1
        try:
            if frame.arbitration_id == FrameId.DRIVE_STATUS:
                self.latest_status = spec.decode("DRIVE_STATUS", frame.data)
            elif frame.arbitration_id == FrameId.NODE_HEARTBEAT:
                signals = spec.decode("NODE_HEARTBEAT", frame.data)
                self.heartbeats[int(signals["node_id"])] = time.monotonic()
        except (ValueError, KeyError):
            # A malformed frame must not stop a commissioning run.
            self.rx_error_frames += 1

    def _collect(self, seconds: float) -> list[tuple[float, can.Message]]:
        """Everything that arrives in the next `seconds`, with arrival times."""
        started = time.monotonic()
        frames: list[tuple[float, can.Message]] = []
        while time.monotonic() - started < seconds:
            now = time.monotonic()
            if self._host_commands and now >= self._next_keepalive:
                self._send_speed_now()
            frame = self.bus.recv(timeout=self.poll)
            if frame is None or frame.is_error_frame:
                continue
            self.rx_frames += 1
            frames.append((time.monotonic(), frame))
            try:
                if frame.arbitration_id == FrameId.DRIVE_STATUS:
                    self.latest_status = spec.decode("DRIVE_STATUS", frame.data)
            except (ValueError, KeyError):
                self.rx_error_frames += 1
        return frames

    def _sample_speed(self, seconds: float) -> list[tuple[float, float]]:
        """Speed against time, from the drive's own status frames."""
        samples: list[tuple[float, float]] = []
        for stamp, frame in self._collect(seconds):
            if frame.arbitration_id != FrameId.DRIVE_STATUS:
                continue
            try:
                signals = spec.decode("DRIVE_STATUS", frame.data)
            except (ValueError, KeyError):
                continue
            samples.append((stamp, float(signals["actual_rpm"])))
        return samples

    @staticmethod
    def _slope(samples: list[tuple[float, float]], min_points: int = 3) -> float | None:
        """Least squares slope in rpm per second, from sampled (time, rpm) pairs."""
        if len(samples) < min_points:
            return None
        origin = samples[0][0]
        xs = [stamp - origin for stamp, _ in samples]
        ys = [rpm for _, rpm in samples]
        try:
            result = statistics.linear_regression(xs, ys)
        except statistics.StatisticsError:
            return None
        return float(result.slope)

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
        self._next_keepalive = time.monotonic() + 0.1

    def _send_speed(self, speed_rpm: int, enable: bool = True, reverse: bool = False,
                    quick_stop: bool = False) -> None:
        self._command = (speed_rpm, int(enable), int(reverse), int(quick_stop))
        self._send_speed_now()

    def _send_estop(self, command: EstopCommand) -> None:
        message = spec.encode("ESTOP_BROADCAST", estop_command=int(command), reserved=0)
        self.bus.send(
            can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False)
        )

    def _send_reset(self, magic: int = spec.FAULT_RESET_MAGIC) -> None:
        message = spec.encode(
            "CMD_FAULT_RESET", node_id=self.drive_node, magic=int(magic), reserved=0
        )
        self.bus.send(
            can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False)
        )

    def _rpm(self) -> float:
        return float(self.latest_status["actual_rpm"]) if self.latest_status else 0.0

    def _fault(self) -> int:
        return int(self.latest_status["fault_code"]) if self.latest_status else -1

    def _wait(self, predicate, timeout: float) -> float | None:
        """Poll until the predicate holds. Returns the elapsed seconds, or None."""
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            self._pump(self.poll)
            if predicate():
                return time.monotonic() - started
        return None

    def _hold(self, button: str, seconds: float) -> None:
        """Hold one of the PLC's operator inputs for a real span of time.

        The reset's guard window is measured on the hold, so the hold has to be wall clock
        even when the rest of the run is as fast as it can go.
        """
        if self.plc is None:
            raise RuntimeError("this step needs the PLC program on the bus")
        setattr(self.plc, button, True)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._pump(self.poll)
        setattr(self.plc, button, False)
        self._pump(self.poll)

    def _ensure_clean(self, timeout: float = 3.0) -> bool:
        """Put the drive back in service before a step that needs a known starting point.

        A step that depends on a fault it did not cause is not a test. This sends the
        guarded reset, and the emergency stop reset, then waits for fault code zero.
        """
        self._take_bus()
        self._send_estop(EstopCommand.RESET)
        self._send_speed(0)
        self._send_reset()
        cleared = self._wait(lambda: self._fault() == 0, timeout)
        return cleared is not None

    def _latched_fault(self, code: FaultCode, timeout: float = 3.0) -> bool:
        """Drive the rig into one specific fault, from a clean start."""
        if not self._ensure_clean():
            return False
        self._send_estop(EstopCommand.STOP)
        return self._wait(lambda: self._fault() == int(code), timeout) is not None

    # ---- the steps ----------------------------------------------------------

    def step_link(self) -> None:
        """The transport opens and reports what it is. Always reachable."""
        self._record(
            "link",
            "transport opens",
            "link",
            "pass",
            f"{describe(self.bus)} at {spec.BITRATE // 1000} kbit/s",
            transport=self.transport,
            channel=self.channel,
            bitrate=spec.BITRATE,
        )

    def step_termination(self) -> None:
        """A multimeter across CAN_H and CAN_L, with the bus powered down.

        Software cannot measure a resistor. On a loopback run this reports not_run and says
        what to do, which is the whole reason the field exists.
        """
        if self.mode != "hardware" or self.termination_ohms is None:
            self._record(
                "termination",
                "bus termination measures 60 ohm",
                "hardware",
                "not_run",
                "cannot measure a resistor in software. Power the bus down, meter CAN_H to "
                "CAN_L, and pass the reading with --termination-ohms",
                expected="55 to 65 ohm, two 120 ohm terminators in parallel",
            )
            return
        ok = 55.0 <= self.termination_ohms <= 65.0
        self._record(
            "termination",
            "bus termination measures 60 ohm",
            "hardware",
            "pass" if ok else "fail",
            f"measured {self.termination_ohms:.1f} ohm",
            expected="55 to 65 ohm",
            measured_ohm=self.termination_ohms,
        )

    def step_nodes(self) -> None:
        """Every node on the bus has to speak before anything else means much."""
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            self._pump(self.poll)
        expected_nodes = {int(spec.NodeId.PLC), self.drive_node, int(spec.NodeId.IO)}
        missing = sorted(expected_nodes - set(self.heartbeats))
        self._record(
            "nodes",
            "every node answers",
            "link",
            "pass" if not missing else "fail",
            "all nodes heard: "
            + ", ".join(
                f"{node_id} {spec.NodeId(node_id).name}" for node_id in sorted(self.heartbeats)
            )
            if not missing
            else f"no heartbeat from node(s) {missing}",
            expected="heartbeats from nodes 1, 2 and 3",
            nodes_found=len(self.heartbeats),
        )

    def step_cadence(self) -> None:
        """Status frames arrive at their documented periods."""
        frames = self._collect(2.2)
        periods: dict[str, float | None] = {}
        for label, frame_id in (
            ("drive_status", FrameId.DRIVE_STATUS),
            ("io_status", FrameId.IO_STATUS),
            ("plc_status", FrameId.PLC_STATUS),
        ):
            stamps = [stamp for stamp, frame in frames if frame.arbitration_id == frame_id]
            gaps = [(later - earlier) * 1000.0 for earlier, later in zip(stamps, stamps[1:])]
            periods[label] = statistics.median(gaps) if gaps else None
        failures = []
        for label, expected_key in (
            ("drive_status", "drive_status_period_ms"),
            ("io_status", "io_status_period_ms"),
            ("plc_status", "plc_status_period_ms"),
        ):
            expected = EXPECT[expected_key]
            measured = periods[label]
            if measured is None:
                failures.append(f"{label}: no frames")
            elif abs(measured - expected) > expected * PERIOD_TOLERANCE:
                failures.append(f"{label}: {measured:.0f} ms, expected {expected:.0f} ms")
        self._record(
            "cadence",
            "status frames keep their periods",
            "link",
            "pass" if not failures else "fail",
            "; ".join(failures) or "all three status streams within 25 percent",
            expected="100 / 100 / 200 ms within 25 percent",
            **{key: round(value, 1) if value is not None else -1 for key, value in periods.items()},
        )

    def step_bus_load(self) -> None:
        """Bus load, measured from what actually arrived."""
        self.rx_frames = 0
        self.rx_error_frames = 0
        window = 2.0
        self._collect(window)
        # Classic frame: 11 bit id, worst case stuffing, plus the 3 bit interframe gap.
        bits_per_frame = 111
        load = (self.rx_frames * bits_per_frame) / (spec.BITRATE * window)
        self._record(
            "bus_load",
            "bus load stays sane",
            "link",
            "pass" if load <= MAX_BUS_LOAD else "fail",
            f"{load * 100:.1f} percent of {spec.BITRATE // 1000} kbit/s across "
            f"{self.rx_frames} frames",
            expected=f"under {MAX_BUS_LOAD * 100:.0f} percent",
            load_percent=round(load * 100, 2),
            frames=self.rx_frames,
            error_frames=self.rx_error_frames,
        )

    def step_scan_time(self) -> None:
        """The PLC's own scan time against the 10 to 20 ms cyclic task it is written for."""
        scan_ms = getattr(self.plc, "latest_cycle_ms", None) if self.plc is not None else None
        if scan_ms is None:
            self._record(
                "scan_time",
                "PLC scan time is inside the cyclic task budget",
                "link",
                "not_run",
                "needs the PLC program on the bus",
            )
            return
        self._record(
            "scan_time",
            "PLC scan time is inside the cyclic task budget",
            "link",
            "pass" if scan_ms <= 20.0 else "fail",
            f"{scan_ms:.2f} ms per scan",
            expected="under 20 ms",
            scan_ms=round(scan_ms, 3),
        )

    def step_speed_tracking(self) -> None:
        """The program's setpoint reaches the motor."""
        if self.plc is None:
            self._record(
                "speed_tracking",
                "setpoint reaches the motor",
                "link",
                "not_run",
                "needs the PLC program on the bus",
            )
            return
        if not self._ensure_clean():
            self._record(
                "speed_tracking",
                "setpoint reaches the motor",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        self._give_bus_back()
        self.plc.setpoint_rpm = 1200
        self._hold("start_button", 0.3)
        elapsed = self._wait(lambda: abs(self._rpm() - 1200) <= 30, 8.0)
        self._record(
            "speed_tracking",
            "setpoint reaches the motor",
            "link",
            "pass" if elapsed is not None else "fail",
            f"settled at {self._rpm():.0f} rpm for a 1200 rpm setpoint",
            expected="within 30 rpm of 1200",
            actual_rpm=round(self._rpm(), 1),
        )

    def step_accel(self) -> None:
        """The ramp matches the documented acceleration rate."""
        if self.plc is None:
            self._record(
                "accel",
                "acceleration matches the documented rate",
                "link",
                "not_run",
                "needs the PLC program on the bus",
            )
            return
        if not self._ensure_clean():
            self._record(
                "accel",
                "acceleration matches the documented rate",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        self._give_bus_back()
        self._hold("stop_button", 0.2)
        self._wait(lambda: abs(self._rpm()) <= 10, 4.0)
        self.plc.setpoint_rpm = 1500
        self._hold("start_button", 0.2)
        # Sample the whole ramp and fit a line through the moving part of it. Fitting is
        # more honest than timing two thresholds: the status frame only reports speed every
        # 100 ms, so a single timestamp carries up to 180 rpm of error.
        samples = self._sample_speed(1.4)
        moving = [(stamp, rpm) for stamp, rpm in samples if 150.0 <= rpm <= 1350.0]
        measured = self._slope(moving)
        expected = EXPECT["accel_rpm_per_s"]
        if measured is None:
            self._record(
                "accel",
                "acceleration matches the documented rate",
                "link",
                "fail",
                f"too few samples during the ramp ({len(moving)})",
                expected=f"{expected:.0f} rpm/s",
            )
            return
        ok = abs(measured - expected) <= expected * RATE_TOLERANCE
        self._record(
            "accel",
            "acceleration matches the documented rate",
            "link",
            "pass" if ok else "fail",
            f"{measured:.0f} rpm/s across {len(moving)} samples of the ramp",
            expected=f"{expected:.0f} rpm/s within {RATE_TOLERANCE * 100:.0f} percent",
            measured_rpm_per_s=round(measured, 1),
            samples=len(moving),
        )
        self._hold("stop_button", 0.2)

    def step_normal_stop(self) -> None:
        """A command stop decelerates at the documented rate."""
        if self.plc is None:
            self._record(
                "normal_stop",
                "stop decelerates at the documented rate",
                "link",
                "not_run",
                "needs the PLC program on the bus",
            )
            return
        if not self._ensure_clean():
            self._record(
                "normal_stop",
                "stop decelerates at the documented rate",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        self._give_bus_back()
        self.plc.setpoint_rpm = 1800
        self._hold("start_button", 0.2)
        if self._wait(lambda: self._rpm() >= 1750, 6.0) is None:
            self._record(
                "normal_stop",
                "stop decelerates at the documented rate",
                "link",
                "fail",
                f"only reached {self._rpm():.0f} rpm before the stop",
                expected="the documented deceleration rate",
            )
            return
        self.plc.stop_button = True
        samples = self._sample_speed(1.8)
        self.plc.stop_button = False
        falling = [(stamp, rpm) for stamp, rpm in samples if 150.0 <= rpm <= 1700.0]
        measured = self._slope(falling)
        expected = -EXPECT["decel_rpm_per_s"]
        if measured is None:
            self._record(
                "normal_stop",
                "stop decelerates at the documented rate",
                "link",
                "fail",
                f"too few samples during the stop ({len(falling)})",
                expected=f"{expected:.0f} rpm/s",
            )
            return
        ok = abs(measured - expected) <= abs(expected) * RATE_TOLERANCE
        self._record(
            "normal_stop",
            "stop decelerates at the documented rate",
            "link",
            "pass" if ok else "fail",
            f"{measured:.0f} rpm/s while stopping from 1800 rpm",
            expected=f"{expected:.0f} rpm/s within {RATE_TOLERANCE * 100:.0f} percent",
            measured_rpm_per_s=round(measured, 1),
            samples=len(falling),
        )

    def step_quick_stop(self) -> None:
        """A quick stop uses the fast rate, and the measurement shows how much faster."""
        if self.plc is None:
            self._record(
                "quick_stop",
                "quick stop uses the fast rate",
                "link",
                "not_run",
                "needs the PLC program on the bus",
            )
            return
        if not self._ensure_clean():
            self._record(
                "quick_stop",
                "quick stop uses the fast rate",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        self._give_bus_back()
        self.plc.setpoint_rpm = 1800
        self._hold("start_button", 0.2)
        if self._wait(lambda: self._rpm() >= 1750, 6.0) is None:
            self._record(
                "quick_stop",
                "quick stop uses the fast rate",
                "link",
                "fail",
                f"only reached {self._rpm():.0f} rpm",
                expected=f"{EXPECT['quick_stop_rpm_per_s']:.0f} rpm/s",
            )
            return
        # Held until the motor has stopped, which is what a person at the bench does.
        self.plc.quick_stop_button = True
        samples = self._sample_speed(1.0)
        self.plc.quick_stop_button = False
        falling = [(stamp, rpm) for stamp, rpm in samples if 100.0 <= rpm <= 1700.0]
        # A quick stop from 1800 rpm is over in 300 ms, which is three status frames. Two
        # points still give an exact slope between them, so this one accepts two.
        measured = self._slope(falling, min_points=2)
        expected = -EXPECT["quick_stop_rpm_per_s"]
        if measured is None:
            self._record(
                "quick_stop",
                "quick stop uses the fast rate",
                "link",
                "fail",
                f"too few samples during the quick stop ({len(falling)})",
                expected=f"{expected:.0f} rpm/s",
            )
            return
        ok = abs(measured - expected) <= abs(expected) * RATE_TOLERANCE
        self._record(
            "quick_stop",
            "quick stop uses the fast rate",
            "link",
            "pass" if ok else "fail",
            f"{measured:.0f} rpm/s while quick stopping from 1800 rpm",
            expected=f"{expected:.0f} rpm/s within {RATE_TOLERANCE * 100:.0f} percent",
            measured_rpm_per_s=round(measured, 1),
            samples=len(falling),
        )
        self._hold("stop_button", 0.2)

    def step_command_timeout(self) -> None:
        """Silence on the bus stops the motor. This is the one that covers a dead controller."""
        if self.plc is not None:
            # Stopping the program stops its commands. The simulator's stand-in heartbeat
            # takes over for the PLC node, so the heartbeat watchdog stays satisfied and
            # the command timeout is the only mechanism that can fire. That is exactly the
            # situation on a bench where the controller has crashed but the bus is alive.
            self.plc.running = False
        if not self._ensure_clean():
            self._record(
                "command_timeout",
                "a silent bus trips the drive",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        # Nothing at all on the bus from this side now: no commands, no resets. The
        # stand-in heartbeat keeps node 1 alive, so the heartbeat watchdog stays satisfied
        # and the command timeout is the only mechanism that can act.
        self._send_speed(0)
        self._host_commands = False
        elapsed = self._wait(
            lambda: self._fault() == int(FaultCode.COMMAND_TIMEOUT),
            EXPECT["command_timeout_ms"] / 1000.0 + 1.5,
        )
        self._record(
            "command_timeout",
            "a silent bus trips the drive",
            "link",
            "pass" if elapsed is not None else "fail",
            f"fault {self._fault()} after {elapsed * 1000:.0f} ms of silence"
            if elapsed is not None
            else f"fault {self._fault()}, expected {int(FaultCode.COMMAND_TIMEOUT)}",
            expected=f"fault {int(FaultCode.COMMAND_TIMEOUT)} at about "
            f"{EXPECT['command_timeout_ms']:.0f} ms",
            fault=self._fault(),
            elapsed_ms=round((elapsed or 0.0) * 1000, 1),
        )

    def step_heartbeat_watchdog(self) -> None:
        """A PLC that is on the bus but no longer running its program."""
        if not self._ensure_clean():
            self._record(
                "heartbeat_watchdog",
                "a stalled PLC trips the heartbeat watchdog",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        # Suppress the stand-in heartbeat so nothing at all claims to be node 1, while
        # commands keep arriving. Only the heartbeat watchdog can catch this.
        quiet = self.simulator is not None
        if quiet:
            self.simulator.plc_heartbeat = False
        try:
            elapsed = self._wait(
                lambda: self._fault() == int(FaultCode.HEARTBEAT_LOST),
                EXPECT["heartbeat_timeout_ms"] / 1000.0 + 2.0,
            )
        finally:
            if quiet:
                self.simulator.plc_heartbeat = True
        self._record(
            "heartbeat_watchdog",
            "a stalled PLC trips the heartbeat watchdog",
            "link",
            "pass" if elapsed is not None else "fail",
            f"fault {self._fault()} after {elapsed * 1000:.0f} ms without a PLC heartbeat"
            if elapsed is not None
            else f"fault {self._fault()}, expected {int(FaultCode.HEARTBEAT_LOST)}",
            expected=f"fault {int(FaultCode.HEARTBEAT_LOST)} at about "
            f"{EXPECT['heartbeat_timeout_ms']:.0f} ms",
            fault=self._fault(),
            elapsed_ms=round((elapsed or 0.0) * 1000, 1),
        )
        self._ensure_clean()

    def step_estop(self) -> None:
        """The stop reaches the drive, latches, and refuses to move when released."""
        if not self._ensure_clean():
            self._record(
                "estop",
                "emergency stop latches",
                "link",
                "fail",
                f"could not clear the fault before the step, fault {self._fault()}",
                expected="fault free before the test",
            )
            return
        self._send_estop(EstopCommand.STOP)
        latched = self._wait(lambda: self._fault() == int(FaultCode.ESTOP), 2.0)
        if latched is None:
            self._record(
                "estop",
                "emergency stop latches",
                "link",
                "fail",
                f"fault {self._fault()} after an emergency stop",
                expected=f"fault {int(FaultCode.ESTOP)}",
            )
            return
        # Release and command motion. A latching stop must refuse to move.
        self._send_estop(EstopCommand.RESET)
        self._send_speed(600)
        stationary = self._wait(lambda: abs(self._rpm()) <= 5, 1.5) is not None
        self._record(
            "estop",
            "emergency stop latches",
            "link",
            "pass" if stationary else "fail",
            "fault latched and the motor stayed stopped after release"
            if stationary
            else f"the motor moved to {self._rpm():.0f} rpm after an emergency stop",
            expected=f"fault {int(FaultCode.ESTOP)}, no motion until a guarded reset",
            fault=self._fault(),
        )

    def step_reset_guard(self) -> None:
        """The guard byte is the difference between a reset and an accident."""
        if not self._latched_fault(FaultCode.ESTOP):
            self._record(
                "reset_guard",
                "reset needs the guard byte",
                "link",
                "fail",
                f"could not latch a known fault to clear, fault {self._fault()}",
                expected="a latched fault before the test",
            )
            return
        fault_before = self._fault()
        self._send_reset(magic=0x00)
        cleared = self._wait(lambda: self._fault() == 0, 0.8)
        if cleared is not None:
            self._record(
                "reset_guard",
                "reset needs the guard byte",
                "link",
                "fail",
                "a reset carrying magic 0x00 cleared the fault",
                expected="the fault stays latched",
                fault_before=fault_before,
            )
            return
        self._send_speed(0)
        self._send_reset()
        cleared = self._wait(lambda: self._fault() == 0, 2.5)
        self._record(
            "reset_guard",
            "reset needs the guard byte",
            "link",
            "pass" if cleared is not None else "fail",
            f"magic 0x00 ignored, fault {fault_before} cleared by the guarded reset"
            if cleared is not None
            else "the guarded reset did not clear the fault",
            expected="magic 0x5A clears, anything else does not",
            fault_before=fault_before,
        )

    def step_thermal(self) -> None:
        """Heating a drive is a bench job, so this never passes on a laptop."""
        self._record(
            "thermal",
            "overtemperature trips and rearms",
            "hardware",
            "not_run",
            "needs the drive heated past 95 C and cooled below 80 C, which no loopback run "
            "can do. The model's thermal trip and re-arm temperature are covered by unit "
            "tests instead",
            expected="trip at 95 C, reset refused above the 80 C re-arm temperature",
        )

    def step_acceptance(self) -> None:
        """The stage 1 and stage 2 acceptance suites, on this same bus."""
        from rigcan.check import Checker

        # The acceptance script expects the program to be idle for its first phase, the way
        # `check --simulate --plc` runs it in CI: phase one drives the bus from the host and
        # needs the command timeout to actually trip, which it cannot do while the program
        # is also sending commands. Phase two puts the program in RUN itself.
        if self.plc is not None:
            self.plc.running = False
        self._host_commands = False
        self._send_speed(0)
        checker = Checker(bus=self.bus, drive_node=self.drive_node, _plc=self.plc)
        results = checker.run()
        if self.plc is not None:
            results = results + checker.run_plc()
        failed = [result for result in results if not result.passed]
        self._record(
            "acceptance",
            "the acceptance suite passes on this bus",
            "link",
            "pass" if not failed else "fail",
            f"{len(results) - len(failed)} of {len(results)} checks passed"
            + ("" if not failed else "; first failure: " + failed[0].name),
            checks=len(results),
            failed=len(failed),
        )

    # ---- the sequence -------------------------------------------------------

    def steps(self) -> list[tuple[str, str]]:
        """The procedure, in the order a person would work through it."""
        return [
            ("link", "transport opens"),
            ("termination", "bus termination measured"),
            ("nodes", "every node answers"),
            ("cadence", "status frames keep their periods"),
            ("bus_load", "bus load stays sane"),
            ("scan_time", "PLC scan time inside budget"),
            ("speed_tracking", "setpoint reaches the motor"),
            ("accel", "acceleration matches the documented rate"),
            ("normal_stop", "stop decelerates at the documented rate"),
            ("quick_stop", "quick stop uses the fast rate"),
            ("command_timeout", "a silent bus trips the drive"),
            ("heartbeat_watchdog", "a stalled PLC trips the watchdog"),
            ("estop", "emergency stop latches"),
            ("reset_guard", "reset needs the guard byte"),
            ("thermal", "overtemperature trips and rearms"),
            ("acceptance", "the acceptance suite passes"),
        ]

    def run(self, only: set[str] | None = None) -> BenchReport:
        for step_id, _title in self.steps():
            if only is not None and step_id not in only:
                continue
            getattr(self, f"step_{step_id}")()
        return self.report


def print_report(report: BenchReport) -> int:
    width = max(len(step.title) for step in report.steps) + 2
    for step in report.steps:
        mark = {"pass": "PASS", "fail": "FAIL", "not_run": "SKIP"}[step.status]
        print(f"{mark}  {step.title:<{width}} {step.detail}")
        if step.status == "fail" and step.expected:
            print(f"{'':<6}{'':<{width}} expected: {step.expected}")
    print()
    print(
        f"{len(report.passed)} passed, {len(report.failed)} failed, "
        f"{len(report.not_run)} not run, on the {report.mode} rig"
    )
    if report.mode != "hardware":
        print("Nothing in this run says anything about real hardware.")
    return 1 if report.failed else 0


def list_steps() -> None:
    print("Bench commissioning steps, in order.\n")
    print("  link      a laptop can exercise this against the simulator")
    print("  hardware  needs the real bench, a meter, or heat\n")
    for step_id, title in Commissioning.steps(Commissioning.__new__(Commissioning)):
        needs = "hardware" if step_id in HARDWARE_STEPS else "link"
        print(f"  {step_id:<18} {needs:<9} {title}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the bench commissioning procedure, on the simulator or on hardware"
    )
    parser.add_argument(
        "--profile",
        choices=["loopback", "hardware"],
        default="hardware",
        help="loopback starts the simulated rig in this process; hardware talks to the bus",
    )
    parser.add_argument("--interface", default="socketcan")
    parser.add_argument("--channel", default="can0")
    parser.add_argument("--drive-node", type=int, default=int(spec.NodeId.DRIVE))
    parser.add_argument(
        "--termination-ohms",
        type=float,
        default=None,
        help="the meter reading across CAN_H and CAN_L, with the bus unpowered",
    )
    parser.add_argument(
        "--steps", default=None, help="comma separated step ids, for example: link,nodes,estop"
    )
    parser.add_argument("--json", default=None, help="where to write the results file")
    parser.add_argument("--list", action="store_true", help="print the procedure and exit")
    args = parser.parse_args(argv)

    if args.list:
        list_steps()
        return 0

    only = {part.strip() for part in args.steps.split(",")} if args.steps else None
    simulator = None
    sim_bus = None
    test_bus = None
    plc = None
    try:
        if args.profile == "loopback":
            # Two handles on the virtual transport: a python-can handle never sees its own
            # transmissions, so one handle makes the rig look dead.
            sim_bus = open_bus("virtual", "bench")
            from rigcan.plc import PlcProgram
            from rigcan.sim import RigSimulator

            plc = PlcProgram(started_at=time.monotonic())
            # A PLC that is powered but not in RUN sends nothing. This run is about a
            # controller that is running, so it goes into RUN first.
            plc.begin()
            simulator = RigSimulator(sim_bus, plc=plc).start()
            test_bus = open_bus("virtual", "bench")
            mode, transport, channel = "loopback", "virtual", "bench"
            print("commissioning the simulated rig (loopback), simulator session")
        else:
            test_bus = open_bus(args.interface, args.channel)
            mode, transport, channel = "hardware", args.interface, args.channel
            print(f"commissioning the rig on {describe(test_bus)}")

        commissioning = Commissioning(
            bus=test_bus,
            mode=mode,
            transport=transport,
            channel=channel,
            plc=plc,
            simulator=simulator,
            drive_node=args.drive_node,
            termination_ohms=args.termination_ohms,
        )
        report = commissioning.run(only=only)
    finally:
        if simulator is not None:
            simulator.stop()
        for bus in (test_bus, sim_bus):
            if bus is not None:
                bus.shutdown()

    print()
    status = print_report(report)

    destination = Path(args.json) if args.json else DEFAULT_JSON
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")
    print(f"\nresults written to {destination}")
    return status


if __name__ == "__main__":
    sys.exit(main())
