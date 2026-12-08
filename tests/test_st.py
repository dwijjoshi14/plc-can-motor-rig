"""The PLC program, its interpreter, and the replay that keeps them honest."""
from __future__ import annotations

import pytest

from rigcan import st


# ---- the interface -----------------------------------------------------------


def test_structured_text_declares_the_published_interface():
    declared = {(name, kind) for _, name, kind in st.st_members()}
    for name, kind in {**st.INPUT_TYPES, **st.OUTPUT_TYPES}.items():
        assert (name, kind) in declared


def test_interface_check_passes_on_the_real_program():
    st.check_interface()


def test_interface_check_rejects_a_member_the_code_does_not_know(monkeypatch):
    monkeypatch.setitem(st.OUTPUT_TYPES, "not_in_the_program", "BOOL")
    with pytest.raises(st.StructuredTextError):
        st.check_interface()


# ---- the interpreter ---------------------------------------------------------


def test_program_parses_into_instructions():
    code = st._Parser(st.tokenize(st.st_body())).program()
    kinds = {instruction[0] for instruction in st.flatten(code)}
    assert kinds == {"set", "if", "call"}


def test_unsupported_statement_is_refused():
    program = "PROGRAM plc_main VAR END_VAR WHILE x DO y := 1; END_WHILE END_PROGRAM"
    with pytest.raises(st.StructuredTextError):
        st._Parser(st.tokenize(program)).program()


def test_timer_call_records_its_preset_from_the_program_text():
    program = (
        "PROGRAM plc_main VAR t : TON; END_VAR t(IN := TRUE, PT := T#100ms); END_PROGRAM"
    )
    code = st._Parser(st.tokenize(program)).program()
    instruction = [item for item in st.flatten(code) if item[0] == "call"][0]
    assert instruction[3]["PT"] == ("time", 0.1)


def test_ton_semantics():
    timer = st.Ton(0.25)
    assert timer(True, 0.1) is False
    assert timer(True, 0.1) is False
    assert timer(True, 0.06) is True
    # dropping the input resets the accumulator
    assert timer(False, 0.01) is False
    assert timer(True, 0.1) is False


# ---- the program's behaviour -------------------------------------------------


def test_start_latches_and_stop_dominates():
    plc = st.PythonPlc()
    out = plc.scan(st.PlcInput(start_button=True, speed_setpoint=1000))
    assert out.run is True and out.enable is True and out.speed_rpm == 1000
    # the button is released, the motor keeps running
    out = plc.scan(st.PlcInput(speed_setpoint=1000))
    assert out.run is True and out.speed_rpm == 1000
    out = plc.scan(st.PlcInput(stop_button=True, speed_setpoint=1000))
    assert out.run is False and out.enable is False and out.speed_rpm == 0


def test_start_is_refused_with_the_guard_open():
    plc = st.PythonPlc()
    out = plc.scan(st.PlcInput(start_button=True, guard_closed=False, speed_setpoint=900))
    assert out.run is False and out.enable is False


def test_a_drive_fault_forces_the_demand_to_zero():
    plc = st.PythonPlc()
    plc.scan(st.PlcInput(start_button=True, speed_setpoint=1200))
    out = plc.scan(st.PlcInput(speed_setpoint=1200, drive_fault=True, drive_latched=True))
    assert out.run is False and out.enable is False and out.speed_rpm == 0


def test_reset_needs_the_button_held():
    plc = st.PythonPlc()
    trace = [st.PlcInput(estop_stop=True, drive_fault=True, reset_button=True)] * 40
    releases = [plc.scan(step) for step in trace]
    assert not any(out.estop_release for out in releases)


def test_reset_fires_once_after_the_hold():
    plc = st.PythonPlc()
    held = [st.PlcInput(estop_stop=True, drive_fault=True, reset_button=True)] * 60
    releases = [plc.scan(step) for step in held]
    assert sum(out.estop_release for out in releases) == 1
    # the drive reset goes out in the same scan as the release, once, not every scan
    assert sum(out.reset_drive for out in releases) == 1


def test_reset_is_refused_while_the_drive_is_hot():
    plc = st.PythonPlc()
    hot = st.PlcInput(estop_stop=True, drive_fault=True, reset_button=True, drive_temp=91.0)
    assert not any(plc.scan(hot).estop_release for _ in range(100))


def test_heartbeat_toggles_on_the_program_heartbeat_period():
    plc = st.PythonPlc()
    # 1.2 s of scans at 10 ms: four or five 250 ms windows, so several transitions
    beats = [plc.scan(st.PlcInput()).heartbeat for _ in range(120)]
    transitions = sum(1 for before, after in zip(beats, beats[1:]) if before != after)
    assert any(beats) and not all(beats)
    assert 3 <= transitions <= 10


# ---- replay ------------------------------------------------------------------


def test_every_scenario_agrees():
    failures = st.verify_all()
    assert failures == []


def test_scenarios_cover_the_safety_mechanisms():
    names = " ".join(st.SCENARIOS)
    for expected in ("e-stop", "guard", "fault", "reset", "heartbeat", "quick stop"):
        assert expected in names


def test_replay_catches_a_divergent_reference():
    class BrokenReference(st.PythonPlc):
        def scan(self, data, dt=st.SCAN_S):
            out = super().scan(data, dt)
            out.enable = not out.enable
            return out

    result = st.replay(st.SCENARIOS["start, run, stop"], reference=BrokenReference())
    assert not result.agrees
    assert "enable" in result.divergences[0].members


def test_a_stuck_timer_would_show_up_as_a_heartbeat_that_never_drops():
    result = st.replay(st.SCENARIOS["idle"])
    beats = [out.heartbeat for out in result.structured_text]
    assert beats and any(beats) and not all(beats)
