"""Single source of truth for the rig's CAN contract.

The DBC file is the contract, not a copy of it: the simulator, the acceptance checker
and the tests all encode and decode through cantools, so a message that cannot be read
from the DBC cannot exist anywhere else. A real rig imports the same file into its PLC
programming tool, which is the point.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

import cantools
from cantools.database.errors import DecodeError, EncodeError

DBC_PATH = Path(__file__).resolve().parents[2] / "can" / "motor_rig.dbc"

#: Bit rate for the rig. 250 kbit/s is the common industrial default and keeps the bus
#: short and slow enough that a two module bench has no termination arguments.
BITRATE = 250_000

#: Classic CAN 2.0A, so eleven bit identifiers and at most eight data bytes.
MAX_PAYLOAD = 8


class NodeId(IntEnum):
    PLC = 1
    DRIVE = 2
    IO = 3
    HOST = 4


class NodeState(IntEnum):
    INIT = 0
    READY = 1
    RUNNING = 2
    FAULT = 3
    SAFE_STOP = 4


class DriveState(IntEnum):
    STOPPED = 0
    RUNNING = 1
    FAULT = 2
    COAST = 3
    SAFE_STOP = 4


class FaultCode(IntEnum):
    NONE = 0
    OVERCURRENT = 1
    OVERTEMPERATURE = 2
    COMMAND_TIMEOUT = 3
    ESTOP = 4
    HEARTBEAT_LOST = 5


class EstopCommand(IntEnum):
    STOP = 1
    RESET = 2


class FrameId(IntEnum):
    """Identifiers, ordered so that priority follows importance.

    CAN arbitration gives the lower identifier the bus, so the emergency stop sits at
    0x020, above every command and every status frame. Putting it at the top of the
    range, as a first draft might, would make the stop button the last thing the bus
    is willing to carry.
    """

    NODE_HEARTBEAT = 0x010
    ESTOP_BROADCAST = 0x020
    CMD_SPEED = 0x100
    CMD_FAULT_RESET = 0x101
    DRIVE_STATUS = 0x180
    IO_STATUS = 0x200
    PLC_STATUS = 0x300


#: Reset guard byte, so a stray frame cannot clear a fault.
FAULT_RESET_MAGIC = 0x5A

#: Timing, in seconds. These are the numbers the watchdog logic uses.
HEARTBEAT_PERIOD = 0.5
HEARTBEAT_TIMEOUT = 1.5
DRIVE_STATUS_PERIOD = 0.1
IO_STATUS_PERIOD = 0.1
PLC_STATUS_PERIOD = 0.2
#: The speed command doubles as a keep alive. No command for this long and the drive
#: stops on its own, which is the difference between a dead PLC and a runaway motor.
COMMAND_TIMEOUT = 1.0


@dataclass(frozen=True)
class Message:
    """One frame, already encoded."""

    frame_id: int
    data: bytes

    @property
    def name(self) -> str:
        return database().get_message_by_frame_id(self.frame_id).name

    @property
    def dlc(self) -> int:
        return len(self.data)


_DATABASE: cantools.database.Database | None = None


def database() -> cantools.database.Database:
    """Load the DBC once per process."""
    global _DATABASE
    if _DATABASE is None:
        _DATABASE = cantools.database.load_file(str(DBC_PATH), strict=True)
    return _DATABASE


def encode(name: str, **signals: object) -> Message:
    """Encode a named message.

    Raises ValueError for a missing signal, a value outside the DBC range or an
    unknown message name, so callers only ever have to catch one exception type
    whether the problem came from cantools or from this module.
    """
    try:
        message = database().get_message_by_name(name)
        data = message.encode({key: value for key, value in signals.items()})
    except (EncodeError, KeyError) as exc:
        raise ValueError(f"{name}: {exc}") from exc
    if len(data) > MAX_PAYLOAD:
        raise ValueError(f"{name} encodes to {len(data)} bytes, above the CAN limit")
    return Message(frame_id=message.frame_id, data=bytes(data))


def decode(name: str, data: bytes) -> dict[str, float | int]:
    """Decode a named message. Raises ValueError if the length does not match the DBC."""
    try:
        message = database().get_message_by_name(name)
        return message.decode(bytes(data), decode_choices=False)
    except (DecodeError, KeyError) as exc:
        raise ValueError(f"{name}: {exc}") from exc


def decode_any(frame_id: int, data: bytes) -> dict[str, float | int]:
    """Decode whatever the frame turns out to be. Raises ValueError if unknown or short."""
    try:
        message = database().get_message_by_frame_id(frame_id)
        return message.decode(bytes(data), decode_choices=False)
    except (DecodeError, KeyError) as exc:
        raise ValueError(f"frame 0x{frame_id:03X}: {exc}") from exc


def known_frame_ids() -> frozenset[int]:
    return frozenset(message.frame_id for message in database().messages)
