"""Bus helpers.

Two transports, one interface: a virtual in-process bus for tests and CI, and any real
python-can interface for the bench. Nothing above this layer knows which is in use, so
the acceptance checker that runs in CI is the same script that runs on hardware.
"""
from __future__ import annotations

import can

from rigcan import spec


def open_bus(interface: str = "virtual", channel: str = "rig", **kwargs) -> can.BusABC:
    """Open a CAN bus.

    `virtual` is python-can's in-process bus: messages sent on one handle reach other
    handles on the same channel within the same process, which is why the simulator has
    to run in the same process as the checker. For hardware, pass the real interface
    name, for example `socketcan` on Linux, `pcan` or `vector` on Windows.
    """
    return can.Bus(interface=interface, channel=channel, bitrate=spec.BITRATE, **kwargs)


def describe(bus: can.BusABC) -> str:
    """A short description for logs, without assuming a particular backend.

    Not every python-can backend exposes an `interface` attribute, so the type name is
    the fallback rather than a hard coded guess.
    """
    kind = getattr(bus, "interface", None) or type(bus).__name__
    channel = getattr(bus, "channel_info", None) or getattr(bus, "channel", None) or "?"
    return f"{kind}:{channel}"
