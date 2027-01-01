"""Python bindings for native HDMI-CEC display control."""

import logging
from dataclasses import dataclass
from enum import StrEnum

# The Redis client imports this without loading the viewer's native wheel.
# tests/test_cec.py checks it against the Rust backend's timeout budget.
MAX_OPERATION_S = 12.0

logger = logging.getLogger(__name__)


class PowerStatus(StrEnum):
    """Outcome of asking the attached display(s) about power state."""

    ON = 'on'
    STANDBY = 'standby'
    #: Transitioning between the two — reported by some TVs.
    TRANSITIONING = 'transitioning'
    #: The adapter transmitted but nothing acknowledged. This is the
    #: normal answer for a plain monitor with no CEC support, which is
    #: a large share of signage installs — not an error.
    NO_PEER = 'no-peer'
    #: The adapter exists but has no CEC link at all (phys addr
    #: f.f.f.f): nothing plugged in, or the sink advertises no CEC.
    NO_LINK = 'no-link'
    #: No CEC adapter on this device at all (e.g. x86 without a dongle).
    NO_ADAPTER = 'no-adapter'
    #: A reply arrived but was not one we understand.
    UNKNOWN = 'unknown'
    #: The query could not be completed — the node would not open, an
    #: ioctl failed, or we could not get on the bus. Deliberately
    #: distinct from ``NO_PEER``: "we could not ask" and "we asked and
    #: nothing answered" look identical to a user but mean opposite
    #: things, and collapsing them is the exact conflation that made GH
    #: #3267 unactionable in the libcec implementation.
    ERROR = 'error'


class CecError(Exception):
    """A CEC device could not be opened or driven."""


class CecBusyError(CecError):
    """Another process holds the CEC bus, so nothing was transmitted.

    Distinct from a failed transmit: callers that latch state on the
    outcome must retry rather than record the command as delivered.
    """


class RemoteKey(StrEnum):
    """A remote-control key, pressed and released over CEC.

    Volume keys go to the audio system (soundbar or AV receiver) when
    one answers, otherwise to the TV. ``MUTE`` toggles: CEC 1.4 has no
    mute key with a fixed outcome that TVs honour reliably. Channel
    keys go to the TV and step its own tuner, so they only do anything
    while the TV is showing a broadcast input.
    """

    VOLUME_UP = 'volume_up'
    VOLUME_DOWN = 'volume_down'
    MUTE = 'mute'
    CHANNEL_UP = 'channel_up'
    CHANNEL_DOWN = 'channel_down'


#: URL action -> key, for the volume and channel endpoints.
VOLUME_ACTIONS = {
    'up': RemoteKey.VOLUME_UP,
    'down': RemoteKey.VOLUME_DOWN,
    'mute': RemoteKey.MUTE,
}
CHANNEL_ACTIONS = {
    'up': RemoteKey.CHANNEL_UP,
    'down': RemoteKey.CHANNEL_DOWN,
}


CEC_ERRORS = (OSError, ImportError, CecError)


@dataclass(frozen=True)
class CecAdapter:
    node: str
    driver: str
    name: str
    capabilities: int
    physical_address: int
    drm_card: int | None
    drm_connector_id: int | None

    @property
    def has_link(self) -> bool:
        return self.physical_address != 0xFFFF

    @property
    def physical_address_str(self) -> str:
        address = f'{self.physical_address:04x}'
        return '.'.join(address)

    @classmethod
    def enumerate(cls) -> list['CecAdapter']:
        from anthias_native import cec as native

        return [cls(*adapter) for adapter in native.adapters()]


def available() -> bool:
    return bool(CecAdapter.enumerate())


def power_status() -> PowerStatus:
    from anthias_native import cec as native

    status = native.power_status()
    if status is None:
        raise CecBusyError('CEC bus busy; query not sent')
    return PowerStatus(status)


def report_adapter_failure(operation: str, node: str, exc: OSError) -> None:
    """Called by the native module when one adapter's ioctl fails.

    The operation still completes on the other adapters, so this only
    records the failure: a log line for the device's own logs, and a
    Sentry event or breadcrumb (``display_telemetry``).
    """
    from anthias_server.lib import display_telemetry

    logger.warning('CEC power %s failed on %s: %s', operation, node, exc)
    display_telemetry.report_cec_adapter_failure(operation, node, exc)


def set_power(on: bool) -> tuple[int, int]:
    """``(acknowledged, attempted)``. Raises ``CecBusyError`` when
    nothing was sent and ``TimeoutError`` when an adapter stalled and
    the others were skipped; either way the command is retried rather
    than recorded as done."""
    from anthias_native import cec as native

    result = native.set_power(on)
    if result is None:
        raise CecBusyError('CEC bus busy; command not sent')
    return result


def switch_input() -> tuple[int, int]:
    """Switch every live display to this device's input (One Touch
    Play): ``<Image View On>`` to the TV, then ``<Active Source>``
    broadcast with the adapter's physical address.

    ``(acknowledged, attempted)``, raising like ``set_power``.
    """
    from anthias_native import cec as native

    result = native.switch_input()
    if result is None:
        raise CecBusyError('CEC bus busy; command not sent')
    return result


def announce(node: str) -> bool:
    """Claim a logical address as Anthias on the adapter at ``node``,
    and keep it, so the TV can ask this input's name (``<Give OSD
    Name>``) and get "Anthias". The kernel answers those queries itself
    while the address is claimed, and claims it again after the TV's
    hot-plug cycle on power-on; every later command keeps it claimed
    too.

    Whether it was claimed (``False`` also when ``node`` has no link).
    Raises ``CecBusyError`` when another process holds the bus, and
    ``TimeoutError`` when the adapter stalled.
    """
    from anthias_native import cec as native

    result = native.announce(node)
    if result is None:
        raise CecBusyError('CEC bus busy; nothing claimed')
    return result


def press_key(key: RemoteKey) -> tuple[int, int]:
    """Press and release ``key`` on every live adapter.

    ``(acknowledged, attempted)``, raising like ``set_power``. CEC
    reports neither the new volume nor the channel, so an
    acknowledgement only means the key was received.
    """
    from anthias_native import cec as native

    result = native.press_key(str(key))
    if result is None:
        raise CecBusyError('CEC bus busy; command not sent')
    return result
