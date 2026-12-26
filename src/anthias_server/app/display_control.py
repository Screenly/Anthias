"""The Display control section of the settings page.

Form fields, the settings they write, and the wording of a connection
test. What is valid is in ``lib/display_config``; the viewer does the
talking (``lib/cec_client.start_test``).
"""

from collections.abc import Mapping
from typing import Any

from django.http import QueryDict
from django.utils.functional import Promise
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext_lazy

from anthias_server.lib import display_config, display_errors, serial_ports
from anthias_server.lib.cec import PowerStatus
from anthias_server.settings import settings

#: Value of the connection dropdown when the address is typed.
CUSTOM = 'custom'

#: Setting and field for keeping a Sharp/NEC display's clock in step
#: (``lib/display_clock``).
CLOCK_SYNC = 'nec_clock_sync'

_MODE_OPTIONS: tuple[tuple[str, str | Promise], ...] = (
    ('auto', gettext_lazy('Automatic')),
    ('nec', 'Sharp/NEC'),
    ('samsung', 'Samsung'),
    ('lg', 'LG'),
    ('cec', 'HDMI-CEC'),
)

_MODE_HINTS = {
    'auto': gettext_lazy(
        'Tries configured displays and built-in Sharp/NEC displays in '
        'the order shown. If none respond, Anthias tries HDMI-CEC.'
    ),
    'nec': gettext_lazy('Always uses Sharp/NEC control.'),
    'samsung': gettext_lazy('Always uses Samsung control (MDC).'),
    'lg': gettext_lazy('Always uses LG control (RS-232C).'),
    'cec': gettext_lazy('Always uses HDMI-CEC, over the HDMI cable.'),
}

_VENDOR_HINTS = {
    'nec': gettext_lazy(
        'Choose Detect for a Compute Module installed in the display.'
    ),
    'samsung': gettext_lazy(
        "In the display's menu, set the MDC connection to RS232C for a "
        'cable or RJ45 for the network, and turn Secured Protocol off.'
    ),
    'lg': gettext_lazy("Connect to the display's RS-232C port."),
}

_EMPTY_LABELS = {
    'nec': gettext_lazy('Detect (Compute Module)'),
    'samsung': gettext_lazy('Not connected'),
    'lg': gettext_lazy('Not connected'),
}

_ADDRESS_LABELS = {
    'nec': gettext_lazy('Network address or serial port'),
    'samsung': gettext_lazy('Network address or serial port'),
    'lg': gettext_lazy('Serial port'),
}

_CUSTOM_LABELS = {
    'nec': gettext_lazy('Network, or another port…'),
    'samsung': gettext_lazy('Network, or another port…'),
    'lg': gettext_lazy('Another port…'),
}

# The field label for each display's ID. lib/display_config's
# ID_NAMES is shared with the REST API's error text, so it stays
# English and the page has its own translated copy.
_ID_LABELS = {
    'nec': gettext_lazy('Monitor ID'),
    'samsung': gettext_lazy('Display ID'),
    'lg': gettext_lazy('Set ID'),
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
        display_config.TARGET_KEYS[vendor]: _('Enter an address.')
        for vendor in display_config.VENDORS
        if mode in ('auto', vendor)
        and post.get(f'{vendor}_connection') == CUSTOM
        and not post.get(f'{vendor}_address', '').strip()
    }


def validate_form(post: QueryDict) -> dict[str, str | bool]:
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
    return {**clean, CLOCK_SYNC: _clock_sync(post)}


def _clock_sync(post: QueryDict) -> bool:
    """The clock switch: an unticked checkbox sends nothing."""
    return post.get(CLOCK_SYNC) == 'on'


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
        target = display_config.without_pin(values[target_key])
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
                'id_label': _ID_LABELS[vendor],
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
        'display_control_clock_sync': (
            bool(settings[CLOCK_SYNC]) if post is None else _clock_sync(post)
        ),
        'display_control_time_zone': _time_zone(),
    }


def _time_zone() -> str:
    from anthias_server.django_project.settings import resolve_time_zone

    return resolve_time_zone()


_POWER_LABELS: dict[str, str | Promise] = {
    PowerStatus.ON: pgettext_lazy('power state', 'On'),
    PowerStatus.STANDBY: pgettext_lazy('power state', 'Standby'),
    PowerStatus.TRANSITIONING: gettext_lazy('Turning on or off'),
}


def describe_test(result: Mapping[str, Any]) -> dict[str, Any]:
    """A viewer's ``display_test`` reply as the page shows it."""
    backend = str(result.get('backend') or 'none')
    label = display_config.LABELS.get(backend, '')
    status = str(result.get('status') or '')
    view: dict[str, Any] = {
        'kind': 'danger',
        'title': '',
        'backend': label,
        'automatic': result.get('mode') == 'auto',
        'power': '',
        'hint': '',
        'unanswered': [
            {
                'label': display_config.LABELS.get(name, ''),
                'problem': str(
                    display_errors.from_reply(reply)
                    or display_errors.describe(name, '')
                ),
            }
            for name, reply in dict(result.get('unanswered') or {}).items()
        ],
    }
    problem = display_errors.from_reply(result)
    if status == PowerStatus.ERROR and problem is None:
        problem = display_errors.describe(
            backend, display_errors.Cause.DISPLAY_FAULT
        )
    if problem is not None:
        view.update(title=problem.problem, hint=problem.hint)
    elif status in _POWER_LABELS:
        view.update(
            kind='success',
            # Translators: %(display)s is a brand, e.g. Sharp/NEC.
            title=_('The %(display)s display answered') % {'display': label},
            power=_POWER_LABELS[status],
        )
    elif status == PowerStatus.UNKNOWN:
        view.update(
            kind='warning',
            title=_('The %(display)s display answered') % {'display': label},
            power=_(
                'Unclear (several displays disagree, or an unknown state)'
            ),
        )
    elif status == PowerStatus.NO_ADAPTER:
        view.update(
            kind='warning',
            title=_('No display to control was found'),
            backend='',
            hint=_(
                'This device has no HDMI-CEC adapter. Choose a Sharp/NEC, '
                'Samsung or LG display above if you have one.'
            ),
        )
    elif backend == 'cec' and status in (
        PowerStatus.NO_PEER,
        PowerStatus.NO_LINK,
    ):
        view.update(
            kind='warning',
            title=_('No HDMI-CEC display answered'),
            hint=_(
                'Check the HDMI cable and that HDMI-CEC is on in the '
                "display's menu. Many monitors do not support it."
            ),
        )
    else:
        fallback = display_errors.describe(backend, '')
        view.update(title=fallback.problem, hint=fallback.hint)
    return view
