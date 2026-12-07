"""The simulator must survive whatever is on the bus."""
from __future__ import annotations

import can
import pytest

from rigcan import spec
from rigcan.bus import open_bus
from rigcan.nodes import DriveNode
from rigcan.sim import RigSimulator
from rigcan.spec import DriveState


@pytest.fixture()
def rig():
    bus = open_bus("virtual", "sim-tests")
    simulator = RigSimulator(bus, tick=0.005)
    yield simulator, bus
    bus.shutdown()


def test_unknown_identifiers_are_ignored(rig) -> None:
    simulator, _ = rig
    frame = can.Message(arbitration_id=0x555, data=bytes(8), is_extended_id=False)
    simulator.handle(frame, 0.0)
    assert simulator.rx_errors == 0
    assert simulator.drive.state is DriveState.STOPPED


def test_malformed_frames_are_counted_not_raised(rig) -> None:
    simulator, _ = rig
    short = can.Message(arbitration_id=int(spec.FrameId.CMD_SPEED), data=b"\x01", is_extended_id=False)
    simulator.handle(short, 0.0)
    assert simulator.rx_errors == 1
    assert simulator.drive.demand_rpm == 0.0


def test_a_speed_command_moves_the_demand(rig) -> None:
    simulator, _ = rig
    message = spec.encode(
        "CMD_SPEED", speed_rpm=800, enable=1, reverse=0, quick_stop=0, ramp_index=0, reserved=0
    )
    simulator.handle(
        can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False), 0.0
    )
    assert simulator.drive.demand_rpm == 800


def test_error_frames_are_ignored(rig) -> None:
    simulator, _ = rig
    error = can.Message(arbitration_id=0, data=b"", is_error_frame=True)
    simulator.handle(error, 0.0)
    assert simulator.rx_errors == 0


def test_estop_broadcast_stops_both_nodes(rig) -> None:
    simulator, _ = rig
    message = spec.encode("ESTOP_BROADCAST", estop_command=1, reserved=0)
    simulator.handle(
        can.Message(arbitration_id=message.frame_id, data=message.data, is_extended_id=False), 0.0
    )
    assert simulator.drive.fault == spec.FaultCode.ESTOP
    assert simulator.io.estop_active is True


def test_the_simulator_emits_status_frames(rig) -> None:
    simulator, bus = rig
    other = open_bus("virtual", "sim-tests")
    try:
        simulator.step(1.0, 0.01)
        received = []
        while True:
            frame = other.recv(timeout=0.05)
            if frame is None:
                break
            received.append(frame.arbitration_id)
        assert int(spec.FrameId.DRIVE_STATUS) in received
        assert int(spec.FrameId.NODE_HEARTBEAT) in received
    finally:
        other.shutdown()


def test_a_drive_with_no_commands_trips_its_timeout(rig) -> None:
    simulator, _ = rig
    drive = simulator.drive
    drive.on_speed_command(0.0, speed_rpm=1000, enable=True, reverse=False, quick_stop=False)
    now = 0.0
    for _ in range(200):
        now += 0.01
        simulator.step(now, 0.01)
        if drive.latched:
            break
    assert drive.fault is spec.FaultCode.COMMAND_TIMEOUT
