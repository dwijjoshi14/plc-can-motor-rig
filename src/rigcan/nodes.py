"""Behaviour models for the two non PLC nodes.

These are pure logic with an injected clock, so the safety behaviour can be tested
without a bus, a thread or a real motor. The simulator in `rigcan.sim` is the thin layer
that connects them to frames.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rigcan import spec
from rigcan.spec import DriveState, FaultCode, NodeId, NodeState


@dataclass
class DriveNode:
    """A variable speed drive with a watchdog.

    The rule that matters: a drive must not keep turning because the controller went
    quiet. Two independent paths enforce that here, a command timeout and a heartbeat
    watchdog, because either one alone has a failure mode.
    """

    node_id: int = int(NodeId.DRIVE)
    max_rpm: int = 3000
    accel_rpm_per_s: float = 1200.0
    decel_rpm_per_s: float = 1800.0
    quick_stop_rpm_per_s: float = 6000.0
    command_timeout: float = spec.COMMAND_TIMEOUT
    heartbeat_timeout: float = spec.HEARTBEAT_TIMEOUT

    #: Trip and re-arm temperatures, with the gap between them doing the hysteresis.
    overtemperature_c: float = 95.0
    reset_max_temperature_c: float = 80.0
    #: Mechanical load multiplier, 1.0 is normal and above that simulates a jam.
    load_factor: float = 1.0

    state: DriveState = DriveState.STOPPED
    actual_rpm: float = 0.0
    demand_rpm: float = 0.0
    fault: FaultCode = FaultCode.NONE
    #: Kept as a float: rounding every scan would throw away the fractional rise and
    #: the model would sit at ambient forever.
    temperature_c: float = 32.0
    current_a: float = 0.0
    last_command_at: float | None = None
    last_plc_heartbeat_at: float | None = None
    started_at: float = 0.0
    _latched_fault: bool = field(default=False, repr=False)
    #: Set by a quick stop and cleared by the next normal command, so the deceleration
    #: rate follows the request rather than the state name.
    _quick_stop_requested: bool = field(default=False, repr=False)

    # ---- inputs -------------------------------------------------------------

    def on_speed_command(
        self, now: float, speed_rpm: int, enable: bool, reverse: bool, quick_stop: bool
    ) -> None:
        """Apply a speed command.

        A command while faulted is accepted as a keep alive but does not move the
        motor: only an explicit reset clears a latched fault.
        """
        self.last_command_at = now
        if self._latched_fault:
            self.demand_rpm = 0.0
            return
        if not enable:
            self.demand_rpm = 0.0
            self._quick_stop_requested = False
            return
        if quick_stop:
            # a quick stop is a deceleration request, not a stop command: hold the
            # demand at zero and bring the rate up, so the motor ramps instead of
            # dropping torque instantly
            self.demand_rpm = 0.0
            self._quick_stop_requested = True
            return

        self._quick_stop_requested = False
        magnitude = min(abs(int(speed_rpm)), self.max_rpm)
        self.demand_rpm = -float(magnitude) if reverse else float(magnitude)
        self.state = DriveState.RUNNING

    def on_heartbeat(self, now: float, node_id: int, node_state: int) -> None:
        """Track the PLC's heartbeat. Other nodes' heartbeats are ignored here.

        The heartbeat watchdog arms only once a PLC heartbeat has actually been seen,
        which is how most drives behave. If the PLC never sends one at all, the command
        timeout is what protects the machine, and that path is tested separately.
        """
        if int(node_id) == int(NodeId.PLC):
            self.last_plc_heartbeat_at = now

    def on_fault_reset(self, now: float, magic: int) -> bool:
        """Clear a latched fault if the guard byte is right. Returns whether it cleared."""
        if int(magic) != spec.FAULT_RESET_MAGIC:
            return False
        if self.temperature_c > self.reset_max_temperature_c:
            # a thermal fault must not be clearable while the drive is still hot
            return False
        self._latched_fault = False
        self.fault = FaultCode.NONE
        self.state = DriveState.STOPPED
        self.demand_rpm = 0.0
        self.last_command_at = now
        return True

    def on_estop(self, now: float, command: int) -> None:
        """Emergency stop latches a fault and drops the demand immediately."""
        if int(command) == int(spec.EstopCommand.STOP):
            self._latch(now, FaultCode.ESTOP, DriveState.COAST)
            self.actual_rpm = 0.0
            self.demand_rpm = 0.0
        elif int(command) == int(spec.EstopCommand.RESET):
            self.on_fault_reset(now, spec.FAULT_RESET_MAGIC)

    # ---- time ---------------------------------------------------------------

    def step(self, now: float, dt: float) -> None:
        """Advance the motor model and apply the two watchdogs."""
        if not self._latched_fault:
            if self.last_plc_heartbeat_at is not None and (
                now - self.last_plc_heartbeat_at > self.heartbeat_timeout
            ):
                self._latch(now, FaultCode.HEARTBEAT_LOST, DriveState.SAFE_STOP)
            elif self.last_command_at is not None and (
                now - self.last_command_at > self.command_timeout
            ):
                self._latch(now, FaultCode.COMMAND_TIMEOUT, DriveState.SAFE_STOP)

        if not self._latched_fault and self.temperature_c >= self.overtemperature_c:
            self._latch(now, FaultCode.OVERTEMPERATURE, DriveState.FAULT)

        rate = self.accel_rpm_per_s
        if self.state is DriveState.COAST or self.state is DriveState.SAFE_STOP:
            rate = self.quick_stop_rpm_per_s
        elif self._quick_stop_requested:
            rate = self.quick_stop_rpm_per_s
        elif abs(self.demand_rpm) < abs(self.actual_rpm):
            rate = self.decel_rpm_per_s

        delta = self.demand_rpm - self.actual_rpm
        max_step = rate * max(dt, 0.0)
        self.actual_rpm += max(-max_step, min(max_step, delta))

        # first order thermal and current behaviour, enough for a status frame
        load = abs(self.actual_rpm) / self.max_rpm * self.load_factor
        target_current = 0.8 + 6.0 * load
        self.current_a += (target_current - self.current_a) * min(1.0, dt * 4.0)
        # heating goes with the square of the load, cooling with the difference to
        # ambient, which is what gives a drive its long thermal time constant
        ambient_c = 32.0
        heat = 9.0 * load * load
        cooling = 0.08 * (self.temperature_c - ambient_c)
        self.temperature_c = max(
            ambient_c, self.temperature_c + (heat - cooling) * max(dt, 0.0)
        )

        if self._latched_fault and self.actual_rpm == 0.0:
            if self.state is not DriveState.FAULT:
                self.state = DriveState.FAULT
        elif not self._latched_fault and self.actual_rpm == 0.0 and self.demand_rpm == 0.0:
            self.state = DriveState.STOPPED

    # ---- outputs ------------------------------------------------------------

    def status_frame(self) -> spec.Message:
        return spec.encode(
            "DRIVE_STATUS",
            actual_rpm=int(round(self.actual_rpm)),
            motor_current_a=round(self.current_a, 2),
            drive_temperature_c=int(round(self.temperature_c)),
            drive_state=int(self.state),
            fault_code=int(self.fault),
        )

    def heartbeat_frame(self, now: float) -> spec.Message:
        state = NodeState.READY
        if self.state is DriveState.RUNNING:
            state = NodeState.RUNNING
        elif self.state is DriveState.FAULT:
            state = NodeState.FAULT
        elif self.state is DriveState.SAFE_STOP:
            state = NodeState.SAFE_STOP
        return spec.encode(
            "NODE_HEARTBEAT",
            node_id=self.node_id,
            node_state=int(state),
            uptime_s=int(now - self.started_at) & 0xFFFF,
            reserved=0,
        )

    @property
    def latched(self) -> bool:
        return self._latched_fault

    def _latch(self, now: float, fault: FaultCode, state: DriveState) -> None:
        self._latched_fault = True
        self.fault = fault
        self.state = state
        self.demand_rpm = 0.0
        self.last_command_at = now


@dataclass
class IoNode:
    """Digital I/O node: an emergency stop button and a guard switch."""

    node_id: int = int(NodeId.IO)
    estop_active: bool = False
    guard_closed: bool = True
    digital_inputs: int = 0b0000_0001
    relays: int = 0
    started_at: float = 0.0

    def step(self, now: float, dt: float) -> None:
        if self.estop_active:
            self.relays = 0

    def status_frame(self) -> spec.Message:
        return spec.encode(
            "IO_STATUS",
            digital_inputs=self.digital_inputs,
            relays=self.relays,
            estop_active=int(self.estop_active),
            guard_closed=int(self.guard_closed),
            io_uptime_s=0,
        )

    def heartbeat_frame(self, now: float) -> spec.Message:
        state = NodeState.FAULT if self.estop_active else NodeState.READY
        return spec.encode(
            "NODE_HEARTBEAT",
            node_id=self.node_id,
            node_state=int(state),
            uptime_s=int(now - self.started_at) & 0xFFFF,
            reserved=0,
        )
