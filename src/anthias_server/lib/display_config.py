"""The display-control settings: what they are and what is valid.

Shared by the Settings page and the v2 API, which write them, and by
the viewer, which compares them to know when to pick a backend again.
The meaning of each is in ``display_backend``, ``necpd``, ``samsung``
and ``lg``.
"""

import ipaddress
import posixpath
import re
from collections.abc import Mapping
from typing import Any

MODES = ('auto', 'nec', 'samsung', 'lg', 'cec')

#: Backends with a target and an ID of their own.
VENDORS = ('nec', 'samsung', 'lg')

LABELS = {
    'cec': 'HDMI-CEC',
    'nec': 'Sharp/NEC',
    'samsung': 'Samsung',
    'lg': 'LG',
}

TARGET_KEYS = {
    'nec': 'nec_display_target',
    'samsung': 'samsung_display_target',
    'lg': 'lg_display_target',
}
ID_KEYS = {
    'nec': 'nec_monitor_id',
    'samsung': 'samsung_display_id',
    'lg': 'lg_set_id',
}
ID_NAMES = {'nec': 'Monitor ID', 'samsung': 'display ID', 'lg': 'Set ID'}
ID_DEFAULTS = {'nec': '1', 'samsung': '0', 'lg': '1'}
_ID_RANGES = {
    'nec': range(1, 101),
    'samsung': range(254),
    'lg': range(1, 100),
}

KEYS = (
    'display_control',
    *(key for v in VENDORS for key in (TARGET_KEYS[v], ID_KEYS[v])),
)

#: Vendors that can be reached over the network, not just a cable.
NETWORK_VENDORS = ('nec', 'samsung')

_SERIAL_PATH = re.compile(r'/dev/[A-Za-z0-9_][A-Za-z0-9._:/-]*')
_HOST_LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?'
_HOST_NAME = re.compile(rf'{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.?')
_HOST_PORT = re.compile(r'(\[[^\]]*\]|[^:\[\]]*)(?::(\d+))?')
_LOOKS_NUMERIC = re.compile(r'[\d.]+')


class DisplayConfigError(ValueError):
    """Invalid settings; ``errors`` maps each bad key to a message."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__(' '.join(errors.values()))
        self.errors = errors


def current(settings: Mapping[str, Any]) -> tuple[str, ...]:
    """The settings the viewer's choice of backend depends on."""
    return tuple(str(settings[key] or '').strip() for key in KEYS)


def mode_of(settings: Mapping[str, Any]) -> str:
    mode = str(settings['display_control'] or 'auto').strip().lower()
    return mode if mode in MODES else 'auto'


def without_pin(target: object) -> str:
    """A target to show or return. One written by hand into
    ``anthias.conf``, or typed and refused, can carry a PIN
    (``tcp://PIN@host`` or ``PIN@host``)."""
    text = str(target or '').strip()
    if text.startswith('/'):
        return text
    return re.sub(r'^(tcp://)?.*@', r'\1', text, flags=re.IGNORECASE)


def _is_host(host: str) -> bool:
    if host.startswith('['):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        # A zone (%eth0) can't be stored: anthias.conf is read with
        # interpolation.
        return '%' not in host
    if _LOOKS_NUMERIC.fullmatch(host):
        # 192.0.2.300 is a mistyped address, not a host name.
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return len(host) <= 253 and bool(_HOST_NAME.fullmatch(host))


def _clean_target(vendor: str, value: str) -> str:
    """``value`` in the form the backend takes; raises ``ValueError``."""
    if not value:
        return ''
    if value.startswith('/'):
        if not _SERIAL_PATH.fullmatch(value) or '..' in value:
            raise ValueError(
                f'"{value}" is not a serial port. Use a path such as '
                '/dev/ttyUSB0.'
            )
        value = posixpath.normpath(value)
        if value.startswith('/dev/serial/'):
            # Links, which Docker leaves out of the viewer container.
            raise ValueError(
                "Anthias can't use the names under /dev/serial. Choose a "
                'detected port, or use a path such as /dev/ttyUSB0.'
            )
        return value
    if vendor not in NETWORK_VENDORS:
        raise ValueError(
            f'{LABELS[vendor]} displays are controlled over a serial port. '
            'Choose a port, or enter a path such as /dev/ttyUSB0.'
        )
    address = value.removeprefix('tcp://').rstrip('/')
    if '@' in address:
        # Never echo the address here: the part before @ is a PIN.
        raise ValueError(
            'Leave the PIN out of the address. Anthias does not support '
            "Secured Protocol; turn it off in the display's menu or use "
            'the serial port.'
        )
    match = _HOST_PORT.fullmatch(address)
    if match is None or not _is_host(match.group(1)):
        raise ValueError(
            f'"{value}" is not a network address or a serial port. Use an '
            'address such as 192.0.2.10, or a path such as /dev/ttyUSB0.'
        )
    port = match.group(2)
    if port is not None and not (len(port) <= 5 and 1 <= int(port) <= 65535):
        raise ValueError(f'Port {port} is not between 1 and 65535.')
    return f'tcp://{address}'


def _clean_id(vendor: str, value: str) -> str:
    if not value:
        return ID_DEFAULTS[vendor]
    allowed = _ID_RANGES[vendor]
    if (
        value.isascii()
        and value.isdigit()
        and len(value) <= 6
        and int(value) in allowed
    ):
        return str(int(value))
    hint = f'a number from {allowed.start} to {allowed.stop - 1}'
    if vendor == 'nec':
        if value.lower() == 'all':
            return 'all'
        if re.fullmatch('[A-Ja-j]', value):
            return value.upper()
        hint += ', "all", or a group letter from A to J'
    raise ValueError(
        f'The {LABELS[vendor]} {ID_NAMES[vendor]} must be {hint}.'
    )


def id_is_valid(vendor: str, value: str) -> bool:
    try:
        _clean_id(vendor, value.strip())
    except ValueError:
        return False
    return True


def validate(
    values: Mapping[str, Any], stored: Mapping[str, Any]
) -> dict[str, str]:
    """The cleaned settings for ``values``, on top of ``stored``.

    Raises ``DisplayConfigError`` naming every field at fault. Only what
    the chosen mode uses is checked: a bad value for another vendor
    keeps its stored one rather than block the save, as the page hides
    that field.
    """
    errors: dict[str, str] = {}
    clean: dict[str, str] = {}

    def text(key: str) -> str:
        return str(values[key] if key in values else stored[key] or '').strip()

    mode = text('display_control').lower() or 'auto'
    if mode not in MODES:
        raise DisplayConfigError(
            {'display_control': f'"{mode}" is not a display control option.'}
        )
    clean['display_control'] = mode
    for vendor in VENDORS:
        used = mode in ('auto', vendor)
        for key, check in (
            (TARGET_KEYS[vendor], _clean_target),
            (ID_KEYS[vendor], _clean_id),
        ):
            try:
                clean[key] = check(vendor, text(key))
            except ValueError as exc:
                if used:
                    errors[key] = str(exc)
                else:
                    clean[key] = str(stored[key] or '')
    # Sharp/NEC alone can be found without a target, on a Compute Module.
    if mode in ('samsung', 'lg'):
        key = TARGET_KEYS[mode]
        if key not in errors and not clean[key]:
            errors[key] = (
                f'Choose how the {LABELS[mode]} display is connected.'
            )
    if errors:
        raise DisplayConfigError(errors)
    return clean
