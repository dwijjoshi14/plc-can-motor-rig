"""Drive behaviour, including the two watchdogs and the thermal model.

Every test drives the model with an explicit clock and re-sends the speed command like
a PLC would, because the command frame doubles as a keep alive and a test that stops
sending correctly trips the timeout.
"""
from __future__ import annotations

import pytest

from rigcan import spec
from rigcan.nodes import DriveNode, IoNode
from rigcan.spec import DriveState, FaultCode

DT = 0.01


def advance(drive: DriveNode, now: float, seconds: float, keepalive: dict | None = None) -> float:
    """Advance the model, optionally behaving like a live PLC."""
    for _ in range(int(round(seconds / DT))):
        now += DT
        if keepalive is not None:
            drive.on_speed_command(now, **keepalive)
        drive.step(now, DT)
    return now


def hold(speed_rpm: int, reverse: bool = False, quick_stop: bool = False) -> dict:
    return dict(speed_rpm=speed_rpm, enable=True, reverse=reverse, quick_stop=quick_stop)


def test_speed_follows_the_demand_within_the_acceleration_limit() -> None:
    drive = DriveNode()
    now = advance(drive, 0.0, 1.0, hold(1200))
    assert 900 <= drive.actual_rpm <= 1200
    now = advance(drive, now, 2.0, hold(1200))
    assert drive.actual_rpm == pytest.approx(1200, abs=1)
    assert drive.state is DriveState.RUNNING


def test_speed_is_clamped_to_the_drive_rating() -> None:
    drive = DriveNode(max_rpm=3000)
    advance(drive, 0.0, 5.0, hold(6000))
    assert drive.actual_rpm == pytest.approx(3000, abs=1)


def test_reverse_gives_a_negative_demand() -> None:
    drive = DriveNode()
    advance(drive, 0.0, 2.0, hold(1000, reverse=True))
    assert drive.actual_rpm == pytest.approx(-1000, abs=1)


def test_quick_stop_is_faster_than_a_normal_stop() -> None:
    def seconds_to_stop(quick: bool) -> float:
        drive = DriveNode()
        now = advance(drive, 0.0, 3.0, hold(2000))
        started = now
        while abs(drive.actual_rpm) > 1 and now - started < 5.0:
            now = advance(drive, now, DT, hold(0, quick_stop=quick))
        return now - started

    normal = seconds_to_stop(False)
    quick = seconds_to_stop(True)
    # deceleration rates are 1800 and 6000 rpm/s from 2000 rpm, so roughly 1.1 s and 0.33 s
    assert quick < normal
    assert normal > 0.9
    assert quick < 0.6


def test_command_timeout_latches_a_fault() -> None:
    drive = DriveNode()
    drive.on_speed_command(0.0, **hold(1500))
    advance(drive, 0.0, spec.COMMAND_TIMEOUT + 0.5)
    assert drive.fault is FaultCode.COMMAND_TIMEOUT
    assert drive.latched
    # the drive first goes to the safe stop state, then settles as FAULT once stopped
    assert drive.state is DriveState.FAULT
    assert drive.actual_rpm == pytest.approx(0.0, abs=1)


def test_missing_plc_heartbeat_takes_precedence_over_a_live_command() -> None:
    drive = DriveNode()
    drive.on_heartbeat(0.0, node_id=int(spec.NodeId.PLC), node_state=2)
    now = 0.0
    for _ in range(400):
        now = advance(drive, now, DT, hold(1500))
        if drive.latched:
            break
    assert drive.fault is FaultCode.HEARTBEAT_LOST


def test_io_heartbeats_never_arm_the_plc_watchdog() -> None:
    # Only node 1 arms it. If a drive could be kept alive by any node's heartbeat, a
    # dead PLC with a healthy IO node would leave the motor turning.
    drive = DriveNode()
    now = 0.0
    for _ in range(300):
        now = advance(drive, now, DT, hold(1500))
        drive.on_heartbeat(now, node_id=int(spec.NodeId.IO), node_state=2)
    assert drive.last_plc_heartbeat_at is None
    assert drive.fault is FaultCode.NONE
    assert drive.actual_rpm == pytest.approx(1500, abs=1)


def test_estop_latches_and_stops_immediately() -> None:
    drive = DriveNode()
    now = advance(drive, 0.0, 2.0, hold(2000))
    drive.on_estop(now, int(spec.EstopCommand.STOP))
    assert drive.fault is FaultCode.ESTOP
    assert drive.state is DriveState.COAST
    assert drive.actual_rpm == 0.0


def test_reset_needs_the_guard_byte() -> None:
    drive = DriveNode()
    drive.on_estop(0.0, int(spec.EstopCommand.STOP))
    assert drive.on_fault_reset(1.0, magic=0x00) is False
    assert drive.fault is FaultCode.ESTOP
    assert drive.on_fault_reset(2.0, magic=spec.FAULT_RESET_MAGIC) is True
    assert drive.fault is FaultCode.NONE


def test_a_hot_drive_refuses_to_reset() -> None:
    drive = DriveNode()
    drive.on_estop(0.0, int(spec.EstopCommand.STOP))
    drive.temperature_c = 90.0
    assert drive.on_fault_reset(1.0, magic=spec.FAULT_RESET_MAGIC) is False
    drive.temperature_c = 60.0
    assert drive.on_fault_reset(2.0, magic=spec.FAULT_RESET_MAGIC) is True


def test_temperature_accumulates_instead_of_being_truncated() -> None:
    # Regression test: rounding to an integer every scan threw away the whole rise and
    # left the drive sitting at ambient forever.
    drive = DriveNode()
    advance(drive, 0.0, 10.0, hold(3000))
    assert drive.temperature_c > 45.0


def test_a_jammed_drive_trips_on_overtemperature() -> None:
    drive = DriveNode(load_factor=3.0)
    now = 0.0
    for _ in range(4000):
        now = advance(drive, now, DT, hold(3000))
        if drive.fault is FaultCode.OVERTEMPERATURE:
            break
    assert drive.fault is FaultCode.OVERTEMPERATURE
    assert drive.state is DriveState.FAULT


def test_status_frame_carries_the_current_state() -> None:
    drive = DriveNode()
    advance(drive, 0.0, 2.0, hold(1000))
    decoded = spec.decode("DRIVE_STATUS", drive.status_frame().data)
    assert decoded["actual_rpm"] == pytest.approx(1000, abs=1)
    assert decoded["drive_state"] == int(DriveState.RUNNING)
    assert decoded["fault_code"] == int(FaultCode.NONE)


def test_heartbeat_frame_names_the_node_and_state() -> None:
    drive = DriveNode()
    advance(drive, 0.0, 1.0, hold(500))
    decoded = spec.decode("NODE_HEARTBEAT", drive.heartbeat_frame(5.0).data)
    assert decoded["node_id"] == int(spec.NodeId.DRIVE)
    assert decoded["node_state"] == int(spec.NodeState.RUNNING)


def test_io_node_drops_its_relays_on_estop() -> None:
    node = IoNode(relays=0b11)
    node.estop_active = True
    node.step(0.0, DT)
    assert node.relays == 0
    decoded = spec.decode("IO_STATUS", node.status_frame().data)
    assert decoded["estop_active"] == 1
