"""The acceptance checker runs against the simulator, and must be able to fail."""
from __future__ import annotations

import time

import pytest

from rigcan.bus import open_bus
from rigcan.check import Checker
from rigcan.sim import RigSimulator


@pytest.fixture()
def checker():
    sim_bus = open_bus("virtual", "check-tests")
    test_bus = open_bus("virtual", "check-tests")
    simulator = RigSimulator(sim_bus).start()
    time.sleep(0.1)
    instance = Checker(bus=test_bus)
    yield instance
    simulator.stop()
    sim_bus.shutdown()
    test_bus.shutdown()


def test_every_acceptance_check_passes_against_the_simulator(checker) -> None:
    results = checker.run()
    failures = [result for result in results if not result.passed]
    assert not failures, "\n".join(f"{f.name}: {f.detail}" for f in failures)
    assert len(results) >= 15


def test_checks_can_fail(monkeypatch) -> None:
    # A checker that cannot fail proves nothing, so this drives one impossible
    # expectation through the same code path the real checks use.
    sim_bus = open_bus("virtual", "check-negative")
    test_bus = open_bus("virtual", "check-negative")
    simulator = RigSimulator(sim_bus).start()
    try:
        time.sleep(0.1)
        instance = Checker(bus=test_bus)
        outcome = instance.wait_for(lambda: False, timeout=0.3, description="nothing at all")
        assert outcome[0] is False
        assert "timed out" in outcome[1]
    finally:
        simulator.stop()
        sim_bus.shutdown()
        test_bus.shutdown()


def test_a_wrong_node_number_breaks_the_reset_check() -> None:
    # The reset frame is addressed, so pointing the checker at node 9 must fail, which
    # is what a mis-set drive address on a real bench looks like.
    sim_bus = open_bus("virtual", "check-address")
    test_bus = open_bus("virtual", "check-address")
    simulator = RigSimulator(sim_bus).start()
    try:
        time.sleep(0.1)
        instance = Checker(bus=test_bus, drive_node=9)
        results = instance.run()
        failed = {result.name for result in results if not result.passed}
        assert "guarded reset clears the fault" in failed
    finally:
        simulator.stop()
        sim_bus.shutdown()
        test_bus.shutdown()
