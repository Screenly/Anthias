"""The Display control section of the settings page.

Form fields, the settings they write, and the wording of a connection
test. What is valid is in ``lib/display_config``; the viewer does the
talking (``lib/cec_client.start_test``).
"""

from collections.abc import Mapping
from typing import Any

from django.http import QueryDict

from anthias_server.lib import display_config, serial_ports
from anthias_server.lib.cec import PowerStatus
from anthias_server.settings import settings

#: Value of the connection dropdown when the address is typed.
CUSTOM = 'custom'

_MODE_OPTIONS = (
    ('auto', 'Automatic'),
    ('nec', 'Sharp/NEC'),
    ('samsung', 'Samsung'),
    ('lg', 'LG'),
    ('cec', 'HDMI-CEC'),
)

_MODE_HINTS = {
    'auto': (
        'Uses the first display below that answers, in the order shown, '
        'then HDMI-CEC. Only displays you set up are tried, and the '
        'Sharp/NEC display around a Compute Module.'
    ),
    'nec': 'Always uses Sharp/NEC control.',
    'samsung': 'Always uses Samsung control (MDC).',
    'lg': 'Always uses LG control (RS-232C).',
    'cec': 'Always uses HDMI-CEC, over the HDMI cable.',
}

_VENDOR_HINTS = {
    'nec': (
        'Leave the connection on "Detect" if the display has this Compute '
        'Module inside.'
    ),
    'samsung': (
        "In the display's menu, set the MDC connection to RS232C for a "
        'cable or RJ45 for the network, and turn Secured Protocol off.'
    ),
    'lg': "Connect to the display's RS-232C port.",
}

_EMPTY_LABELS = {
    'nec': 'Detect (Compute Module)',
    'samsung': 'Not connected',
    'lg': 'Not connected',
}

_ADDRESS_LABELS = {
    'nec': 'Network address or serial port',
    'samsung': 'Network address or serial port',
    'lg': 'Serial port',
}

_CUSTOM_LABELS = {
    'nec': 'Network, or another port…',
    'samsung': 'Network, or another port…',
    'lg': 'Another port…',
}


def form_values(post: QueryDict) -> dict[str, str]:
    """The settings a submitted form describes, not yet checked."""
    values = {'display_control': post.get('display_control', '')}
    for vendor in display_config.VENDORS:
        choice = post.get(f'{vendor}_connection', '')
        values[display_config.TARGET_KEYS[vendor]] = (
            post.get(f'{vendor}_address', '') if choice == CUSTOM else choice
        )
        values[display_config.ID_KEYS[vendor]] = post.get(f'{vendor}_id', '')
    return values


def _missing_address(post: QueryDict) -> dict[str, str]:
    """Another port chosen and nothing typed: not the same as leaving
    the display unset, which is what an empty target means."""
    mode = post.get('display_control', '')
    return {
        display_config.TARGET_KEYS[vendor]: 'Enter an address.'
        for vendor in display_config.VENDORS
        if mode in ('auto', vendor)
        and post.get(f'{vendor}_connection') == CUSTOM
        and not post.get(f'{vendor}_address', '').strip()
    }


def validate_form(post: QueryDict) -> dict[str, str]:
    """The settings to store. Raises ``DisplayConfigError``."""
    missing = _missing_address(post)
    try:
        clean = display_config.validate(form_values(post), settings)
    except display_config.DisplayConfigError as exc:
        raise display_config.DisplayConfigError(
            {**exc.errors, **missing}
        ) from exc
    if missing:
        raise display_config.DisplayConfigError(missing)
    return clean


def context(
    post: QueryDict | None = None,
    errors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The section's fields: the stored settings, or what was submitted
    when it is shown again with ``errors``."""
    errors = errors or {}
    values: Mapping[str, Any] = settings if post is None else form_values(post)
    ports = serial_ports.list_ports()
    paths = {port.path for port in ports}
    vendors = []
    for vendor in display_config.VENDORS:
        target_key = display_config.TARGET_KEYS[vendor]
        id_key = display_config.ID_KEYS[vendor]
        target = str(values[target_key] or '').strip()
        custom = bool(target and target not in paths)
        if post is not None:
            custom = post.get(f'{vendor}_connection') == CUSTOM
        vendors.append(
            {
                'key': vendor,
                'label': display_config.LABELS[vendor],
                'hint': _VENDOR_HINTS[vendor],
                'target': target,
                'connection': CUSTOM if custom else target,
                'address': target if custom else '',
                'empty_label': _EMPTY_LABELS[vendor],
                'custom_label': _CUSTOM_LABELS[vendor],
                'address_label': _ADDRESS_LABELS[vendor],
                'id': str(
                    values[id_key] or display_config.ID_DEFAULTS[vendor]
                ),
                'id_label': display_config.ID_NAMES[vendor][0].upper()
                + display_config.ID_NAMES[vendor][1:],
                'target_error': errors.get(target_key, ''),
                'id_error': errors.get(id_key, ''),
            }
        )
    return {
        'display_control_mode': display_config.mode_of(values),
        'display_control_modes': [
            {'value': value, 'label': label, 'hint': _MODE_HINTS[value]}
            for value, label in _MODE_OPTIONS
        ],
        'display_control_vendors': vendors,
        'display_control_ports': ports,
        'display_control_errors': dict(errors),
        'display_control_custom': CUSTOM,
    }


_POWER_LABELS: dict[str, str] = {
    PowerStatus.ON: 'on',
    PowerStatus.STANDBY: 'in standby',
    PowerStatus.TRANSITIONING: 'turning on or off',
}

_CHECKS = {
    'nec': (
        "Check the display's Monitor Control setting, the cable or network, "
        'and the Monitor ID.'
    ),
    'samsung': (
        "Check the display's MDC connection setting, the cable or network, "
        'and the display ID.'
    ),
    'lg': 'Check the cable or adapter, and the Set ID.',
    'cec': (
        "Check the HDMI cable and that HDMI-CEC is on in the display's menu. "
        'Many monitors do not support it.'
    ),
}


def describe_test(result: Mapping[str, Any]) -> dict[str, Any]:
    """A viewer's ``display_test`` reply as the page shows it."""
    backend = str(result.get('backend') or 'none')
    label = display_config.LABELS.get(backend, '')
    error = str(result.get('error') or '')
    status = str(result.get('status') or '')
    view: dict[str, Any] = {
        'kind': 'danger',
        'title': 'The connection test failed',
        'backend': label or 'None',
        'automatic': result.get('mode') == 'auto',
        'power': '',
        'error': error,
        'check': _CHECKS.get(backend, ''),
        'unanswered': [
            {'label': display_config.LABELS.get(name, name), 'reason': reason}
            for name, reason in dict(result.get('unanswered') or {}).items()
        ],
    }
    if error or status == PowerStatus.ERROR:
        view['error'] = error or 'The display could not be asked.'
        return view
    if status in _POWER_LABELS:
        view.update(
            kind='success',
            title=f'The {label} display answered',
            power=_POWER_LABELS[status],
            check='',
        )
    elif status == PowerStatus.UNKNOWN:
        view.update(
            kind='warning',
            title=f'The {label} display answered',
            power='unclear (several displays disagree, or an unknown state)',
            check='',
        )
    elif status == PowerStatus.NO_ADAPTER:
        view.update(
            kind='warning',
            title='No display to control was found',
            backend='None',
            check=(
                'This device has no HDMI-CEC adapter. Choose a Sharp/NEC, '
                'Samsung or LG display above if you have one.'
            ),
        )
    else:
        view.update(kind='warning', title=f'No {label} display answered')
    return view
