"""The DBC is the contract, so it gets tested like code."""
from __future__ import annotations

import pytest

from rigcan import spec
from rigcan.spec import DriveState, EstopCommand, FaultCode, FrameId, NodeState


def test_database_loads_with_the_expected_messages() -> None:
    names = {message.name for message in spec.database().messages}
    assert names == {
        "NODE_HEARTBEAT",
        "CMD_SPEED",
        "CMD_FAULT_RESET",
        "DRIVE_STATUS",
        "IO_STATUS",
        "PLC_STATUS",
        "ESTOP_BROADCAST",
    }


def test_frame_ids_agree_with_the_python_enum() -> None:
    for member in FrameId:
        message = spec.database().get_message_by_frame_id(int(member))
        assert message.name == member.name


def test_no_message_exceeds_classic_can() -> None:
    for message in spec.database().messages:
        assert message.length <= spec.MAX_PAYLOAD, f"{message.name} is {message.length} bytes"
        assert message.is_extended_frame is False, f"{message.name} uses an extended id"


def test_signed_speed_survives_a_negative_round_trip() -> None:
    encoded = spec.encode(
        "CMD_SPEED", speed_rpm=-1750, enable=1, reverse=1, quick_stop=0, ramp_index=0, reserved=0
    )
    decoded = spec.decode("CMD_SPEED", encoded.data)
    assert decoded["speed_rpm"] == -1750
    assert decoded["reverse"] == 1


def test_current_scales_by_two_decimals() -> None:
    encoded = spec.encode(
        "DRIVE_STATUS",
        actual_rpm=0,
        motor_current_a=12.34,
        drive_temperature_c=40,
        drive_state=0,
        fault_code=0,
    )
    assert spec.decode("DRIVE_STATUS", encoded.data)["motor_current_a"] == pytest.approx(12.34, abs=0.01)


def test_every_message_round_trips() -> None:
    samples = {
        "NODE_HEARTBEAT": dict(node_id=2, node_state=2, uptime_s=1234, reserved=0),
        "CMD_SPEED": dict(speed_rpm=1200, enable=1, reverse=0, quick_stop=0, ramp_index=0, reserved=0),
        "CMD_FAULT_RESET": dict(node_id=2, magic=spec.FAULT_RESET_MAGIC, reserved=0),
        "DRIVE_STATUS": dict(
            actual_rpm=-900, motor_current_a=4.25, drive_temperature_c=41, drive_state=1, fault_code=0
        ),
        "IO_STATUS": dict(digital_inputs=3, relays=1, estop_active=0, guard_closed=1, io_uptime_s=99),
        "PLC_STATUS": dict(scan_count=555, cycle_time_ms=10.0, plc_state=2, active_faults=0),
        "ESTOP_BROADCAST": dict(estop_command=1, reserved=0),
    }
    for name, values in samples.items():
        message = spec.encode(name, **values)
        decoded = spec.decode(name, message.data)
        for key, value in values.items():
            assert decoded[key] == pytest.approx(value, abs=0.05), f"{name}.{key}"


def test_value_tables_agree_with_the_python_enums() -> None:
    status = spec.database().get_message_by_name("DRIVE_STATUS")
    state_choices = status.get_signal_by_name("drive_state").choices
    fault_choices = status.get_signal_by_name("fault_code").choices
    assert {int(key) for key in state_choices} == {int(member) for member in DriveState}
    assert {int(key) for key in fault_choices} == {int(member) for member in FaultCode}

    heartbeat = spec.database().get_message_by_name("NODE_HEARTBEAT")
    assert {int(key) for key in heartbeat.get_signal_by_name("node_state").choices} == {
        int(member) for member in NodeState
    }

    estop = spec.database().get_message_by_name("ESTOP_BROADCAST")
    assert {int(key) for key in estop.get_signal_by_name("estop_command").choices} == {
        int(member) for member in EstopCommand
    }


def test_out_of_range_values_are_rejected() -> None:
    with pytest.raises(ValueError):
        spec.encode(
            "CMD_SPEED", speed_rpm=20_000, enable=1, reverse=0, quick_stop=0, ramp_index=0, reserved=0
        )


def test_wrong_length_frames_are_rejected() -> None:
    with pytest.raises(ValueError):
        spec.decode("CMD_SPEED", b"\x01\x02")


def test_the_reset_guard_byte_is_the_documented_value() -> None:
    assert spec.FAULT_RESET_MAGIC == 0x5A
