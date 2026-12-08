"""Guards on the recording that feeds the online demo.

The demo is the only part of this repository a recruiter sees without cloning it, so the
data behind it is checked like any other artifact: it has to parse, it has to reference the
contract in the DBC, and it has to keep saying that it came from the simulator.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from rigcan import record, spec

SESSION = Path(__file__).resolve().parents[1] / "demo" / "data" / "session.json"


@pytest.fixture(scope="module")
def session():
    return json.loads(SESSION.read_text(encoding="utf-8"))


def test_recording_exists():
    assert SESSION.is_file(), "run python -m rigcan.record to regenerate the demo data"
    assert SESSION.stat().st_size > 4000


def test_recording_says_it_is_simulated(session):
    meta = session["meta"]
    assert meta["mode"] == "simulated"
    assert meta["hardware_validation"] is False
    # The page repeats this to the reader, so it is not buried in a file nobody opens.
    assert "simulator" in meta["note"].lower()


def test_every_message_in_the_recording_is_in_the_dbc(session):
    known = spec.known_frame_ids()
    for message in session["messages"]:
        assert message["id"] in known
    for frame in session["frames"][:50]:
        assert frame[1] in known


def test_frame_payloads_match_their_signal_lists(session):
    by_id = {message["id"]: message for message in session["messages"]}
    for frame in session["frames"]:
        message = by_id[frame[1]]
        assert len(frame) == 2 + len(message["signals"]), message["name"]


def test_frames_and_samples_are_in_time_order(session):
    timestamps = [frame[0] for frame in session["frames"]]
    assert timestamps == sorted(timestamps)
    sample_times = [sample[0] for sample in session["samples"]]
    assert sample_times == sorted(sample_times)
    assert sample_times[-1] <= session["meta"]["duration_ms"]


def test_the_session_actually_exercises_the_safety_behaviour(session):
    """A recording that only spins the motor would make a poor demo and a weak check.

    The scripted session has to contain a latching stop and a command timeout, because
    those are the two behaviours the project is really about.
    """
    faults = {sample[5] for sample in session["samples"]}
    assert int(spec.FaultCode.ESTOP) in faults
    assert int(spec.FaultCode.COMMAND_TIMEOUT) in faults

    peak = max(sample[1] for sample in session["samples"])
    assert peak >= 1500, "the motor should reach at least 1500 rpm in the recording"

    labels = " ".join(event["label"] for event in session["events"]).lower()
    assert "emergency stop" in labels
    assert "silent" in labels
    assert "reset" in labels


def test_sample_columns_match_the_rows(session):
    width = len(session["sample_columns"])
    for sample in session["samples"]:
        assert len(sample) == width


def test_script_is_ordered_and_inside_the_session():
    times = [entry[0] for entry in record.SCRIPT]
    assert times == sorted(times)
    assert all(0 < t < record.SESSION_SECONDS for t in times)
