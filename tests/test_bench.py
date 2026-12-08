"""Tests for the commissioning tool.

The point of these is that the bench procedure's bookkeeping can be checked on a laptop:
which steps may pass without hardware, which may not, and what the results file claims.
They deliberately do not try to prove a motor spins. That needs the bench.
"""
from __future__ import annotations

import json
import time

import pytest

from rigcan import bench, spec
from rigcan.bus import open_bus
from rigcan.plc import PlcProgram
from rigcan.sim import RigSimulator


@pytest.fixture
def loopback():
    """A simulated rig on the virtual transport, wired the way the CLI wires it."""
    sim_bus = open_bus("virtual", "bench-test")
    plc = PlcProgram(started_at=time.monotonic())
    plc.begin()
    simulator = RigSimulator(sim_bus, plc=plc).start()
    host = open_bus("virtual", "bench-test")
    try:
        yield host, plc, simulator
    finally:
        simulator.stop()
        host.shutdown()
        sim_bus.shutdown()


def test_hardware_steps_are_never_reported_as_passed_in_loopback(loopback):
    host, plc, simulator = loopback
    commissioning = bench.Commissioning(
        bus=host, mode="loopback", transport="virtual", channel="bench-test",
        plc=plc, simulator=simulator,
    )
    report = commissioning.run(only={"link", "termination", "thermal"})

    statuses = {step.id: step.status for step in report.steps}
    assert statuses["link"] == "pass"
    # These two cannot be true without a meter and a heat source. If either ever reports a
    # pass in a loopback run, the tool is lying about what it verified.
    assert statuses["termination"] == "not_run"
    assert statuses["thermal"] == "not_run"

    termination = next(step for step in report.steps if step.id == "termination")
    assert termination.needs == "hardware"
    assert "multimeter" in termination.detail.lower() or "meter" in termination.detail.lower()


def test_results_file_does_not_claim_hardware_validation(loopback):
    host, plc, simulator = loopback
    report = bench.Commissioning(
        bus=host, mode="loopback", transport="virtual", channel="bench-test",
        plc=plc, simulator=simulator,
    ).run(only={"link"})

    document = report.to_json()
    assert document["environment"]["hardware_validation"] is False
    assert document["environment"]["mode"] == "loopback"
    assert document["summary"] == {"steps": 1, "passed": 1, "failed": 0, "not_run": 0}
    assert json.loads(json.dumps(document))["steps"][0]["id"] == "link"


def test_termination_reading_is_graded_when_given():
    """The one hardware step whose answer can be supplied by the operator."""
    bus = open_bus("virtual", "bench-test")
    try:
        good = bench.Commissioning(
            bus=bus, mode="hardware", transport="socketcan", channel="can0",
            termination_ohms=60.4,
        )
        good.step_termination()
        assert good.report.steps[-1].status == "pass"
        assert good.report.steps[-1].measurements["measured_ohm"] == pytest.approx(60.4)

        bad = bench.Commissioning(
            bus=bus, mode="hardware", transport="socketcan", channel="can0",
            termination_ohms=120.0,
        )
        bad.step_termination()
        assert bad.report.steps[-1].status == "fail"
    finally:
        bus.shutdown()


def test_missing_reading_stays_unverified_rather_than_passing():
    bus = open_bus("virtual", "bench-test")
    try:
        commissioning = bench.Commissioning(
            bus=bus, mode="hardware", transport="socketcan", channel="can0",
        )
        commissioning.step_termination()
        step = commissioning.report.steps[-1]
        assert step.status == "not_run"
        assert "--termination-ohms" in step.detail
    finally:
        bus.shutdown()


def test_every_step_id_has_an_implementation(loopback):
    host, plc, simulator = loopback
    commissioning = bench.Commissioning(
        bus=host, mode="loopback", transport="virtual", channel="bench-test",
        plc=plc, simulator=simulator,
    )
    ids = [step_id for step_id, _title in commissioning.steps()]
    assert len(ids) == len(set(ids)), "step ids must be unique"
    for step_id in ids:
        assert callable(getattr(commissioning, f"step_{step_id}", None)), step_id
    # The two steps that need physical work have to be declared as such.
    assert bench.HARDWARE_STEPS == {"termination", "thermal"}


def test_nodes_and_cadence_pass_on_the_simulated_bus(loopback):
    host, plc, simulator = loopback
    report = bench.Commissioning(
        bus=host, mode="loopback", transport="virtual", channel="bench-test",
        plc=plc, simulator=simulator,
    ).run(only={"nodes", "cadence", "bus_load"})

    for step in report.steps:
        assert step.status == "pass", f"{step.id}: {step.detail}"
    cadence = next(step for step in report.steps if step.id == "cadence")
    assert cadence.measurements["drive_status"] == pytest.approx(
        bench.EXPECT["drive_status_period_ms"], rel=0.25
    )


def test_report_exit_status_only_counts_attempted_failures(capsys):
    report = bench.BenchReport(
        mode="loopback", transport="virtual", channel="bench", bitrate=spec.BITRATE,
        started_at="2026-01-01T00:00:00+00:00",
    )
    report.steps.extend([
        bench.StepResult("a", "passes", "link", "pass", "fine"),
        bench.StepResult("b", "needs hardware", "hardware", "not_run", "no meter"),
    ])
    assert bench.print_report(report) == 0
    assert "Nothing in this run says anything about real hardware" in capsys.readouterr().out

    report.steps.append(bench.StepResult("c", "breaks", "link", "fail", "wrong"))
    assert bench.print_report(report) == 1


def test_list_flag_prints_the_procedure(capsys):
    assert bench.main(["--list"]) == 0
    printed = capsys.readouterr().out
    assert "termination" in printed
    assert "hardware" in printed


def test_expected_rates_match_the_drive_model():
    """The expectations the bench grades against have to be the model's own numbers.

    If someone retunes the drive and forgets this table, every bench run would report a
    failure that is really a stale constant.
    """
    from rigcan.nodes import DriveNode

    drive = DriveNode()
    assert bench.EXPECT["accel_rpm_per_s"] == drive.accel_rpm_per_s
    assert bench.EXPECT["decel_rpm_per_s"] == drive.decel_rpm_per_s
    assert bench.EXPECT["quick_stop_rpm_per_s"] == drive.quick_stop_rpm_per_s
    assert bench.EXPECT["rearm_temperature_c"] == drive.reset_max_temperature_c
