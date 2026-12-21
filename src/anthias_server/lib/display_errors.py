"""Why display control failed, in words an operator can act on.

The viewer, which has the exception, names its cause (``classify``) and
sends only that and the target. The server turns the cause into a
message (``describe``). The text of an OS or library error therefore
never leaves the viewer: it goes to the viewer's log, through
``redact``. A cause the server does not know gets the plain fallback.
"""

import errno
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Cause(StrEnum):
    PORT_MISSING = 'port-missing'
    PORT_DENIED = 'port-denied'
    PORT_BUSY = 'port-busy'
    NOT_SERIAL = 'not-serial'
    UNREACHABLE = 'unreachable'
    HOST_UNKNOWN = 'host-unknown'
    REFUSED = 'refused'
    CONNECTION_LOST = 'connection-lost'
    NO_REPLY = 'no-reply'
    UNEXPECTED_REPLY = 'unexpected-reply'
    REJECTED = 'rejected'
    SECURED = 'secured'
    PIN_ADDRESS = 'pin-address'
    NOT_CONFIGURED = 'not-configured'
    SETTINGS_INVALID = 'settings-invalid'
    DISPLAY_FAULT = 'display-fault'
    BUSY = 'busy'
    STARTING = 'starting'
    VIEWER = 'viewer'
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class Problem:
    """What went wrong, and what to do about it."""

    problem: str
    hint: str

    def __str__(self) -> str:
        return f'{self.problem} {self.hint}'


# ---------------------------------------------------------------------------
# Viewer: exception to cause
# ---------------------------------------------------------------------------

_USERINFO = re.compile(r'(?<=tcp://)[^\s"\']*@|[^\s/"\']+@')

_SERIAL_ERRNOS = {
    errno.ENOENT: Cause.PORT_MISSING,
    # The adapter was pulled out, or its node outlived it.
    errno.ENODEV: Cause.PORT_MISSING,
    errno.ENXIO: Cause.PORT_MISSING,
    errno.EIO: Cause.PORT_MISSING,
    errno.EACCES: Cause.PORT_DENIED,
    errno.EPERM: Cause.PORT_DENIED,
    errno.EBUSY: Cause.PORT_BUSY,
    errno.ENOTTY: Cause.NOT_SERIAL,
    errno.EINVAL: Cause.NOT_SERIAL,
    errno.EISDIR: Cause.NOT_SERIAL,
    errno.ENOTDIR: Cause.PORT_MISSING,
}

_NETWORK_ERRNOS = {
    errno.ECONNREFUSED: Cause.REFUSED,
    errno.EHOSTUNREACH: Cause.UNREACHABLE,
    errno.EHOSTDOWN: Cause.UNREACHABLE,
    errno.ENETUNREACH: Cause.UNREACHABLE,
    errno.ENETDOWN: Cause.UNREACHABLE,
    errno.ETIMEDOUT: Cause.UNREACHABLE,
    errno.ECONNRESET: Cause.CONNECTION_LOST,
    errno.ECONNABORTED: Cause.CONNECTION_LOST,
    errno.EPIPE: Cause.CONNECTION_LOST,
}

_CEC_ERRNOS = {
    errno.ENOENT: Cause.PORT_MISSING,
    errno.ENODEV: Cause.PORT_MISSING,
    errno.ENXIO: Cause.PORT_MISSING,
    errno.EACCES: Cause.PORT_DENIED,
    errno.EPERM: Cause.PORT_DENIED,
    errno.EBUSY: Cause.BUSY,
}


def redact(text: object) -> str:
    """``text`` for the log, without the PIN of a ``tcp://PIN@host`` or
    ``PIN@host`` address."""
    return _USERINFO.sub('****@', str(text))


def _target(backend: str) -> str:
    """Where the backend talks to its display, without any PIN or
    adapter serial number (``/dev/serial/by-id/...`` carries one)."""
    from anthias_server.lib import display_config, necpd
    from anthias_server.settings import settings

    key = display_config.TARGET_KEYS.get(backend)
    if key is None:
        return ''
    where = str(settings[key] or '').strip()
    if not where and backend == 'nec':
        try:
            where = necpd.target() or ''
        except Exception:
            where = ''
    if where.startswith('/'):
        where = posixpath.normpath(where)
        if where.startswith('/dev/serial/'):
            return where.rpartition('/')[0]
    elif backend == 'nec' and where and '://' not in where:
        # necpd looks a bare name up as a host; the others open it.
        where = f'tcp://{where}'
    return redact(where)


def _configuration_cause(
    backend: str, exc: BaseException, where: str
) -> Cause:
    from anthias_server.lib import display_config, display_telemetry
    from anthias_server.settings import settings

    if '@' in where:
        return Cause.PIN_ADDRESS
    secured = display_telemetry.native_types('SecuredProtocolError')
    if secured and isinstance(exc.__cause__, secured):
        return Cause.SECURED
    id_key = display_config.ID_KEYS.get(backend)
    if (
        id_key
        and where.startswith('tcp://')
        and backend in display_config.NETWORK_VENDORS
        and display_config.id_is_valid(backend, str(settings[id_key] or ''))
    ):
        # Everything else that can be wrong with a network target.
        return Cause.HOST_UNKNOWN
    return Cause.SETTINGS_INVALID


def _transport_cause(exc: BaseException, where: str) -> Cause:
    """A port or connection that failed: before a command (opening it)
    or during one, which the binding names in ``command``."""
    number = getattr(exc.__cause__, 'errno', None)
    if where.startswith('tcp://'):
        if number is not None:
            return _NETWORK_ERRNOS.get(number, Cause.UNREACHABLE)
        if getattr(exc, 'command', None) is None:
            return Cause.HOST_UNKNOWN
        return Cause.CONNECTION_LOST
    if number is not None:
        return _SERIAL_ERRNOS.get(number, Cause.UNKNOWN)
    return Cause.CONNECTION_LOST


def classify(backend: str, exc: BaseException) -> Cause:
    """The cause of a failed display operation."""
    from anthias_server.lib import cec, display_telemetry, necpd
    from anthias_server.lib import vendor_display as vendor

    def native(suffix: str) -> bool:
        types = display_telemetry.native_types(suffix)
        return bool(types) and isinstance(exc, types)

    where = _target(backend)
    if isinstance(
        exc,
        cec.CecBusyError
        | necpd.NecBusyError
        | necpd.NecPreemptedError
        | vendor.DisplayBusyError,
    ):
        return Cause.BUSY
    if isinstance(
        exc, necpd.NecUnavailableError | vendor.DisplayNotConfiguredError
    ):
        return Cause.NOT_CONFIGURED
    if isinstance(
        exc, necpd.NecConfigurationError | vendor.DisplayConfigurationError
    ):
        return _configuration_cause(backend, exc, where)
    if native('TimeoutError'):
        opening = getattr(exc, 'command', None) is None
        if opening and where.startswith('tcp://'):
            return Cause.UNREACHABLE
        return Cause.NO_REPLY
    if native('NotSupportedError'):
        return Cause.REJECTED
    if native('ProtocolError'):
        # Sharp/NEC: a well-formed reply carrying an error status.
        if getattr(exc, 'code', None) is not None:
            return Cause.REJECTED
        return Cause.UNEXPECTED_REPLY
    if native('TransportError'):
        return _transport_cause(exc, where)
    if backend == 'cec' and isinstance(exc, TimeoutError):
        return Cause.NO_REPLY
    if backend == 'cec' and isinstance(exc, OSError):
        return _CEC_ERRNOS.get(exc.errno or 0, Cause.UNKNOWN)
    return Cause.UNKNOWN


def failure(backend: str, exc: BaseException) -> dict[str, str]:
    """What the viewer sends about ``exc``: its cause as ``error``, and
    the ``backend`` and ``target`` it was using."""
    return {
        'backend': backend,
        'error': str(classify(backend, exc)),
        'target': _target(backend),
    }


# ---------------------------------------------------------------------------
# Server: cause to message
# ---------------------------------------------------------------------------

_ADAPTER = re.compile(r'/dev/(tty(USB|ACM)|serial/)')

_A_BRAND = {'nec': 'a Sharp/NEC', 'samsung': 'a Samsung', 'lg': 'an LG'}

_ID_HINT = {
    'nec': 'the Monitor ID matches the one in its menu',
    'samsung': 'the Display ID matches the one in its menu',
    'lg': 'the Set ID matches the one in its menu',
}

_FALLBACK = Problem(
    'Something went wrong while controlling the display.',
    'Try again. If it keeps happening, restart the device.',
)

#: Named in full: these messages also show away from that section.
_SETTINGS = 'Settings → Display control'

_TRY_AGAIN = 'Wait a few seconds, then try again.'
_OR_RESTART = f"{_TRY_AGAIN} If that doesn't help, restart the device."


def _cec_problem(cause: str) -> Problem:
    if cause == Cause.PORT_MISSING:
        return Problem(
            "Can't find the HDMI-CEC adapter.",
            "Check that it's plugged in, then restart the device.",
        )
    if cause == Cause.PORT_DENIED:
        return Problem(
            "Anthias isn't allowed to use the HDMI-CEC adapter.",
            'Restart the device, then try again.',
        )
    if cause == Cause.NO_REPLY:
        return Problem(
            "The display didn't reply over HDMI-CEC.",
            "Check the HDMI cable, and that HDMI-CEC is on in the display's "
            'menu.',
        )
    return _FALLBACK


def _serial_problem(cause: str, backend: str, port: str) -> Problem | None:
    from anthias_server.lib.display_config import LABELS

    label = LABELS[backend]
    adapter = bool(_ADAPTER.match(port))
    if cause == Cause.PORT_MISSING:
        if adapter:
            return Problem(
                f"Can't find the serial adapter at {port}.",
                "Check that it's plugged in, then choose it again under "
                f'{_SETTINGS}.',
            )
        return Problem(
            f"Can't find the serial port {port}.",
            f'Choose another port under {_SETTINGS}.',
        )
    if cause == Cause.PORT_DENIED:
        return Problem(
            f"Anthias isn't allowed to use the serial port {port}.",
            _OR_RESTART,
        )
    if cause == Cause.PORT_BUSY:
        return Problem(
            f'Something else is using the serial port {port}.',
            'Stop any other software that uses it, or restart the device, '
            'then try again.',
        )
    if cause == Cause.NOT_SERIAL:
        return Problem(
            f"{port} isn't a serial port.",
            f'Choose one of the detected ports under {_SETTINGS}.',
        )
    if cause == Cause.CONNECTION_LOST:
        return Problem(
            f'Lost the connection to the serial port {port}.',
            'Check that the adapter is plugged in, then try again.'
            if adapter
            else _TRY_AGAIN,
        )
    if cause == Cause.NO_REPLY:
        menu = (
            'its MDC connection is set to RS232C, '
            if backend == 'samsung'
            else ''
        )
        return Problem(
            f"The {label} display didn't reply.",
            'Check that the display has power, the cable is connected at '
            f'both ends, {menu}and {_ID_HINT[backend]}.',
        )
    if cause == Cause.UNEXPECTED_REPLY:
        return Problem(
            f'Something replied, but not the way {_A_BRAND[backend]} display '
            'does.',
            'Check that you chose the right brand and port, and that the '
            "cable goes to the display's control port.",
        )
    return None


def _network_problem(cause: str, backend: str, host: str) -> Problem | None:
    from anthias_server.lib.display_config import LABELS

    label = LABELS[backend]
    if cause == Cause.UNREACHABLE:
        return Problem(
            f"Can't reach a display at {host}.",
            'Check that the display has power and is connected to the '
            'network, and that the address is right.',
        )
    if cause == Cause.HOST_UNKNOWN:
        return Problem(
            f"Can't find {host} on the network.",
            "Check the address for typos, or enter the display's IP address.",
        )
    if cause == Cause.REFUSED:
        setting = (
            'its MDC connection is set to RJ45'
            if backend == 'samsung'
            else 'network control is turned on in its menu'
        )
        return Problem(
            f'The device at {host} refused the connection.',
            f"Check that this is the display's address, and that {setting}.",
        )
    if cause == Cause.CONNECTION_LOST:
        return Problem(
            f'The display at {host} closed the connection.',
            'Close any other software that controls this display, then try '
            'again.',
        )
    if cause == Cause.NO_REPLY:
        return Problem(
            f"The {label} display at {host} didn't reply.",
            "Check that this is the display's address, and that "
            f'{_ID_HINT[backend]}.',
        )
    if cause == Cause.UNEXPECTED_REPLY:
        return Problem(
            f'Something at {host} replied, but not the way '
            f'{_A_BRAND[backend]} display does.',
            'Check that you chose the right brand, and that this is the '
            "display's address.",
        )
    return None


def _vendor_problem(cause: str, backend: str) -> Problem:
    from anthias_server.lib.display_config import ID_NAMES, LABELS

    label = LABELS[backend]
    if cause == Cause.REJECTED:
        return Problem(
            f'The {label} display refused the command.',
            'If the display is in standby, turn it on with its remote and '
            'try again. Otherwise, check its menu for a setting that blocks '
            'external control.',
        )
    if cause == Cause.SECURED:
        return Problem(
            'The Samsung display has Secured Protocol turned on, which '
            "Anthias doesn't support.",
            "Turn Secured Protocol off in the display's menu, or connect it "
            'with a serial cable.',
        )
    if cause == Cause.PIN_ADDRESS:
        return Problem(
            "Anthias doesn't support connecting with a PIN.",
            "Turn Secured Protocol off in the display's menu, then enter "
            'the address without the PIN.',
        )
    if cause == Cause.NOT_CONFIGURED:
        if backend == 'nec':
            return Problem(
                'No Sharp/NEC display is built around this device.',
                'If the display is connected by cable or network, choose '
                f'how under {_SETTINGS}.',
            )
        return Problem(
            f"The {label} display's connection isn't set.",
            f'Choose it under {_SETTINGS}.',
        )
    if cause == Cause.SETTINGS_INVALID:
        name = ID_NAMES[backend]
        return Problem(
            f"The {label} display's settings aren't valid.",
            f'Check the connection and the {name} under {_SETTINGS}, then '
            'save again.',
        )
    if cause == Cause.DISPLAY_FAULT:
        return Problem(
            f'The {label} display reported a problem with its power.',
            'Check the display itself for a warning light or message.',
        )
    return _FALLBACK


def describe(backend: str, cause: str, target: str = '') -> Problem:
    """The message for a cause. ``target`` as ``failure`` sent it."""
    from anthias_server.lib.display_config import VENDORS

    if cause == Cause.BUSY:
        return Problem(
            'Anthias is already talking to the display.', _TRY_AGAIN
        )
    if cause == Cause.STARTING:
        return Problem('Display control is still starting.', _TRY_AGAIN)
    if cause == Cause.VIEWER:
        return Problem(
            "The part of Anthias that controls the display isn't responding.",
            'Wait a minute, then try again. If it keeps happening, restart '
            'the device.',
        )
    if backend == 'cec':
        return _cec_problem(cause)
    if backend not in VENDORS:
        return _FALLBACK
    where = redact(target)
    specific = None
    if where.startswith('tcp://'):
        host = where.removeprefix('tcp://').rpartition('@')[2].rstrip('/')
        specific = _network_problem(cause, backend, host)
    elif where:
        specific = _serial_problem(cause, backend, where)
    return specific or _vendor_problem(cause, backend)


def from_reply(reply: Mapping[str, Any]) -> Problem | None:
    """The problem a viewer reply names, or ``None`` without one."""
    cause = str(reply.get('error') or '')
    if not cause:
        return None
    return describe(
        str(reply.get('backend') or ''),
        cause,
        str(reply.get('target') or ''),
    )
