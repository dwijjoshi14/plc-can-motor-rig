"""The structured text program running as a node on the bus."""
from __future__ import annotations

import time

import can

from rigcan import spec, st
from rigcan.bus import open_bus
from rigcan.check import Checker
from rigcan.plc import PlcProgram
from rigcan.sim import RigSimulator


def _frame(message: spec.Message) -> can.Message:
    return can.Message(
        arbitration_id=message.frame_id, data=message.data, is_extended_id=False
    )


def run_rig(seconds: float = 0.0):
    """A simulated rig with the program on it, plus a second handle to watch the bus."""
    sim_bus = open_bus("virtual", "test-plc")
    program = PlcProgram(started_at=time.monotonic())
    simulator = RigSimulator(sim_bus, plc=program).start()
    watch = open_bus("virtual", "test-plc")
    if seconds:
        time.sleep(seconds)
    return simulator, program, watch, sim_bus


def teardown(simulator, watch, sim_bus):
    simulator.stop()
    watch.shutdown()
    sim_bus.shutdown()


def test_program_does_not_transmit_until_it_is_in_run():
    simulator, program, watch, sim_bus = run_rig(0.2)
    try:
        sent = []
        while True:
            frame = watch.recv(timeout=0.05)
            if frame is None:
                break
            sent.append(frame.arbitration_id)
        # the stand-in heartbeat and status frames are the simulator's, not the program's
        assert spec.FrameId.CMD_SPEED not in sent
        assert program.running is False
    finally:
        teardown(simulator, watch, sim_bus)


def test_the_program_drives_the_motor_through_its_buttons():
    simulator, program, watch, sim_bus = run_rig(0.3)
    try:
        program.begin()
        time.sleep(0.2)
        program.setpoint_rpm = 1000
        program.start_button = True
        time.sleep(0.15)
        program.start_button = False

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if abs(simulator.drive.actual_rpm - 1000) <= 30:
                break
            time.sleep(0.05)
        assert abs(simulator.drive.actual_rpm - 1000) <= 30

        program.stop_button = True
        time.sleep(0.1)
        program.stop_button = False
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if abs(simulator.drive.actual_rpm) <= 10:
                break
            time.sleep(0.05)
        assert abs(simulator.drive.actual_rpm) <= 10
    finally:
        teardown(simulator, watch, sim_bus)


def test_the_program_releases_an_estop_it_was_reset_from():
    simulator, program, watch, sim_bus = run_rig(0.3)
    try:
        program.begin()
        time.sleep(0.2)
        # a stop from any node latches in the drive and in the program
        watch.send(_frame(spec.encode("ESTOP_BROADCAST", estop_command=1, reserved=0)))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if simulator.drive.fault is spec.FaultCode.ESTOP:
                break
            time.sleep(0.02)
        assert simulator.drive.fault is spec.FaultCode.ESTOP

        # a short press must not clear it
        program.reset_button = True
        time.sleep(0.15)
        program.reset_button = False
        time.sleep(0.4)
        assert simulator.drive.fault is spec.FaultCode.ESTOP

        # holding it past the guard window does
        program.reset_button = True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if simulator.drive.fault is spec.FaultCode.NONE:
                break
            time.sleep(0.05)
        program.reset_button = False
        assert simulator.drive.fault is spec.FaultCode.NONE
    finally:
        teardown(simulator, watch, sim_bus)


def test_the_program_layer_inputs_come_from_the_bus():
    simulator, program, watch, sim_bus = run_rig(0.3)
    try:
        program.begin()
        time.sleep(0.3)
        assert program.drive_seen is True
        assert program.drive_fault == 0
        inputs = program.inputs(time.monotonic())
        assert inputs.drive_seen is True
        assert inputs.guard_closed is True
        # the heartbeat is a 250 ms square wave, so it is asserted on the bus by the
        # acceptance check rather than sampled at one arbitrary instant here
    finally:
        teardown(simulator, watch, sim_bus)


def test_checker_phase_reports_only_its_own_results():
    simulator, program, watch, sim_bus = run_rig(0.3)
    try:
        checker = Checker(bus=watch, _plc=program)
        checker.record("first", (True, "ok"))
        start = len(checker.results)
        checker.record("second", (True, "ok"))
        assert len(checker.results) - start == 1
    finally:
        teardown(simulator, watch, sim_bus)


def test_scan_rate_is_the_documented_one():
    assert st.SCAN_S == 0.01
