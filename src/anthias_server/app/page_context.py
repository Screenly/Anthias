"""Page-context helpers for server-rendered Django views.

Each function returns the dict a corresponding template needs.
The DRF API views in api/views/v2.py call the same primitives
(diagnostics, device_helper, settings) so the JSON and HTML
surfaces stay in lockstep without going through the HTTP API.
"""

import functools
import logging
import os
import zoneinfo
from datetime import datetime, timedelta
from os import getenv, statvfs
from typing import Any

import psutil
from django.template.defaultfilters import filesizeformat
from django.utils.functional import Promise
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext, pgettext_lazy

from anthias_common import (
    board,
    device_helper,
    display_stats,
    storage_health,
    undervoltage,
)
from anthias_common.board import LOW_RAM_THRESHOLD_KB
from anthias_common.utils import (
    clamp_screen_rotation,
    connect_to_redis,
    get_node_mac_address,
    is_balena_app,
    memory_cache_mib,
)
from anthias_server.lib import diagnostics, display_clock, display_power
from anthias_server.lib.github import is_up_to_date
from anthias_server.lib.timezone import format_utc_offset
from anthias_server.settings import settings

_redis = connect_to_redis()
logger = logging.getLogger(__name__)

# One log line per process for a broken diagnostic, so a persistent
# failure is visible without repeating on every page render.
_logged_power_failure = False


def _parse_iso(value: Any) -> Any:
    """ISO string from the Redis latch → aware datetime, or ``None``.

    The latch stores ISO strings because it round-trips through JSON;
    templates want datetimes so they can use ``|naturaltime`` and
    render "8 minutes ago" instead of a UTC timestamp an operator
    would have to convert in their head.

    A naive value is forced to UTC rather than returned as-is. We only
    ever write offset-aware strings, but ``fromisoformat`` happily
    parses a naive one, and ``naturaltime`` then compares it against a
    naive *local* now instead of an aware UTC one. On a device in any
    non-UTC zone that renders the offset as elapsed time: a brown-out
    one minute ago on a US-Eastern player shows as "3 hours from now".
    Stamping UTC is correct rather than merely defensive, because UTC
    is what the writer emits.
    """
    from datetime import UTC, datetime

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _power_warning() -> dict[str, Any] | None:
    """Under-voltage banner state, or ``None`` when there's nothing
    to say.

    Returned from :func:`navbar` so the banner renders on every page
    rather than only on System Info. An operator whose screen is
    glitching goes to the Schedule page to look at their content, not
    to a diagnostics tab, so that is where the explanation has to
    meet them.

    A power supply that can't keep up corrupts the SD card over time,
    which is a much worse outcome than the visible glitching that
    usually prompts the support ticket, hence a persistent banner
    rather than a dismissible toast.
    """
    try:
        state = undervoltage.get_state(_redis)
    except Exception:
        # Never let a diagnostic break page rendering, but do not fail
        # silently either: this returns None, which renders no banner,
        # so a broken probe is indistinguishable from a healthy supply
        # and would hide a real under-voltage from the operator.
        global _logged_power_failure
        if not _logged_power_failure:
            _logged_power_failure = True
            logger.warning(
                'Could not read under-voltage state for the banner; '
                'power warnings are not being shown.',
                exc_info=True,
            )
        return None

    if not undervoltage.should_warn(state):
        return None

    return {
        'active': state['active'],
        'seen_since_boot': state['seen_since_boot'],
        'count': state['count'],
        'first_seen': _parse_iso(state['first_seen']),
        'last_seen': _parse_iso(state['last_seen']),
    }


def _power_state() -> dict[str, Any]:
    """Full under-voltage state for the System Info card.

    Unlike :func:`_power_warning` this always returns a dict: the
    card reports "no problems detected" and "not supported on this
    device" as well as the alert.
    """
    try:
        state = undervoltage.get_state(_redis)
    except Exception:
        state = {
            'supported': False,
            'active': False,
            'seen_since_boot': False,
            'first_seen': None,
            'last_seen': None,
            'count': 0,
        }
    state['warn'] = undervoltage.should_warn(state)
    state['first_seen'] = _parse_iso(state['first_seen'])
    state['last_seen'] = _parse_iso(state['last_seen'])
    return state


def _blank_storage_state() -> dict[str, Any]:
    """What the storage helpers report when the probe itself failed.

    ``supported`` false rather than a healthy-looking zero: the card
    might be fine or might be on fire, and the UI says which of those
    it knows.
    """
    return {
        'supported': False,
        'status': storage_health.STATUS_UNKNOWN,
        'media': {'kind': 'unknown'},
    }


def _storage_state() -> dict[str, Any]:
    try:
        return storage_health.get_state(_redis, settings.get_configdir())
    except Exception:
        # Never let a diagnostic break page rendering.
        return _blank_storage_state()


# Verdict → the shape of thing that has gone wrong, which is what
# picks the copy. Deliberately finer-grained than the API's ``status``:
# "the card went read-only" and "the card is returning corrupt data"
# are the same severity and the same fix, but an operator recognises
# their own symptom in one of them and not the other, and being
# recognised is what gets the banner read instead of dismissed.
_STORAGE_CRITICAL_KINDS = ('full', 'read_only', 'write_failing', 'errors_now')

# What to call the thing on screen. Anthias runs from an SD card on
# most of the fleet, from soldered eMMC on the compute modules, and
# from an SSD on x86, so a hardcoded "memory card" would be plainly
# wrong on two of the three and would cost the warning its
# credibility with the operator reading it.
# Translators: these nouns are inserted into the storage warning
# banner's sentences, e.g. "The memory card is returning errors".
_STORAGE_NOUNS = {
    'sd': gettext_lazy('memory card'),
    'emmc': gettext_lazy('built-in storage'),
    'disk': gettext_lazy('drive'),
}


def _bad_blocks(media: dict[str, Any] | None) -> int:
    """Blocks the drive has found bad, across both SMART dialects.

    ``reallocated``/``pending`` are ATA-only fields and NVMe reports
    the same class of fault as ``media_errors``. Counting only the ATA
    pair meant an NVMe drive with media errors fell through to the
    wear copy and was told it had "used N% of the writes it was built
    for" -- the mismatched story :func:`_storage_kind` exists to
    prevent, just on the other bus.
    """
    smart = (media or {}).get('smart') or {}
    return (
        (smart.get('reallocated_sectors') or 0)
        + (smart.get('pending_sectors') or 0)
        + (smart.get('media_errors') or 0)
    )


def _storage_kind(state: dict[str, Any]) -> str | None:
    status = state.get('status')

    if status == storage_health.STATUS_FULL:
        return 'full'
    if status == storage_health.STATUS_FAILING:
        # Ordered by how directly the operator feels it. A read-only
        # filesystem is the one they will already have noticed
        # (nothing they change sticks), so it wins over the reasons
        # that produced it.
        if state.get('read_only'):
            return 'read_only'
        if state.get('write_ok') is False or state.get(
            'write_failed_since_boot'
        ):
            return 'write_failing'
        return 'errors_now'
    if status == storage_health.STATUS_ERRORS:
        return 'errors_past'
    if status == storage_health.STATUS_WEAR:
        # Wear and bad blocks are the same severity and reach the same
        # verdict, but they are not the same story and they do not
        # have the same fix. Measured on the x86 testbed: an SSD with
        # zero wear (Wear_Leveling_Count at 100) and a PASSED overall
        # self-assessment, but 4 reallocated and 4 pending sectors.
        # Telling that operator their drive is "worn out" sends them
        # looking at write volume when the drive is actually failing
        # to read blocks it already wrote.
        if _bad_blocks(state.get('media')):
            return 'bad_sectors'
        return 'wear'
    return None


def _storage_warning() -> dict[str, Any] | None:
    """Memory-card banner state, or ``None`` when there's nothing to
    say.

    Returned from :func:`navbar` alongside the under-voltage banner,
    for the same reason: the two failures a Raspberry Pi actually dies
    of are a bad power supply and a worn-out card, and neither is
    something an operator goes looking for on a diagnostics page.

    The pair is also causally linked, which is why the copy for one
    mentions the other. Under-voltage is one of the main things that
    corrupts cards, so a device showing both banners has one problem,
    not two.
    """
    state = _storage_state()
    if not storage_health.should_warn(state):
        return None

    kind = _storage_kind(state)
    if kind is None:
        return None

    media = state.get('media') or {}
    media_kind = str(media.get('kind') or 'unknown')
    return {
        'kind': kind,
        'severity': 'critical'
        if kind in _STORAGE_CRITICAL_KINDS
        else 'warning',
        # eMMC is soldered to the board, so "replace the card" is
        # advice the operator physically cannot follow. The template
        # swaps it for the module swap instead.
        'replaceable': media_kind != 'emmc',
        'media_kind': media_kind,
        'media_noun': _STORAGE_NOUNS.get(media_kind, gettext_lazy('storage')),
        'errors_count': state.get('errors_count'),
        # Errors seen during THIS boot. errors_count is ext4's
        # superblock counter and is cumulative over the filesystem's
        # life, so copy that says "since it last restarted" has to
        # use this one or it reports a five-year-old total as today's
        # news.
        'errors_new': state.get('errors_new') or 0,
        'last_error': _parse_iso(state.get('last_error')),
        'write_reason': state.get('write_reason'),
        'wear_pct': media.get('wear_pct'),
        'wear_is_exact': bool(media.get('wear_is_exact')),
        'pre_eol': media.get('pre_eol'),
        # Counted here rather than in the template so the copy can
        # state a number instead of hedging.
        'bad_sectors': _bad_blocks(media),
    }


def _storage_card() -> dict[str, Any]:
    """Full storage detail for the System Info card.

    Unlike :func:`_storage_warning` this always returns a dict: the
    card reports "no problems detected" and "we couldn't check" as
    well as the alert.
    """
    # Copied before mutating: get_state builds a fresh dict per call
    # in production, but this function has no way to know that, and
    # _parse_iso is destructive on a second application -- it returns
    # None for an already-parsed datetime, so re-decorating the same
    # dict would silently blank every timestamp. Not mutating a value
    # we did not create removes the whole question.
    state = dict(_storage_state())
    state['warn'] = storage_health.should_warn(state)
    state['kind'] = _storage_kind(state)
    state['first_error'] = _parse_iso(state.get('first_error'))
    state['last_error'] = _parse_iso(state.get('last_error'))
    state['last_check'] = _parse_iso(state.get('last_check'))

    # Lifetime writes are the closest thing a plain SD card gives to a
    # wear figure, and the raw kilobyte count means nothing to anyone.
    written_kb = state.get('lifetime_written_kb')
    state['lifetime_written'] = (
        filesizeformat(written_kb * 1024) if written_kb else None
    )

    state['bad_sectors'] = _bad_blocks(state.get('media'))
    return state


def navbar() -> dict[str, Any]:
    """Shared by every page; merged into context by helpers.template()."""
    return {
        'is_balena': is_balena_app(),
        'controller_mode': bool(settings['controller_mode']),
        'up_to_date': is_up_to_date(),
        'player_name': settings['player_name'],
        'power_warning': _power_warning(),
        'storage_warning': _storage_warning(),
        'managed_by': _managed_by(),
        'auth_off': not settings['auth_backend'],
        'pending_joins': _pending_joins(),
    }


def _pending_joins() -> int:
    """Join requests waiting for approval, for the Screens tab badge."""
    if not settings['controller_mode']:
        return 0
    from django.utils import timezone

    from anthias_server.controller.models import JoinRequest

    try:
        return JoinRequest.objects.filter(
            expires_at__gte=timezone.now()
        ).count()
    except Exception:
        logger.exception('Could not count join requests')
        return 0


def _managed_by() -> str | None:
    """Name of the controller managing this screen, for the banner."""
    from anthias_server.lib import management

    try:
        controller = management.current_controller()
    except Exception:
        logger.exception('Could not read the management state')
        return None
    return controller.name if controller else None


def _resolved_resolution() -> dict[str, Any]:
    """Active display resolution (reported by the viewer) with a
    fallback to the operator-configured value from settings.

    The viewer publishes 'viewer:display_resolution' to Redis every
    minute with a 3-minute TTL. When the key is present we trust it
    over the configured value — that's the actual screen the player
    is rendering to. When it's absent (key expired, viewer never
    detected an output, single-process dev runs), we surface the
    configured value with a 'configured' label so the operator knows
    it's the requested mode rather than the live one.
    """
    live = _redis.get('viewer:display_resolution')
    if live:
        return {'value': live, 'source': 'live'}
    return {'value': settings['resolution'], 'source': 'configured'}


_DISPLAY_BACKEND_LABELS: dict[str, str | Promise] = {
    'cec': 'HDMI-CEC',
    'nec': gettext_lazy('Sharp/NEC control'),
    'samsung': 'Samsung MDC',
    'lg': 'LG RS-232C',
    # Translators: no display-control backend is in use.
    'none': gettext_lazy('None'),
}


#: How each graded row's state is shown: a label and an icon next to
#: the color, so the state never depends on color alone.
_HEALTH_STATES: dict[str, dict[str, str | Promise]] = {
    'ok': {'label': gettext_lazy('OK'), 'icon': 'ti-circle-check'},
    'warn': {'label': gettext_lazy('Warning'), 'icon': 'ti-alert-triangle'},
    'fail': {'label': gettext_lazy('Failure'), 'icon': 'ti-alert-octagon'},
    'unsupported': {
        'label': gettext_lazy('Not supported'),
        'icon': 'ti-circle-minus',
    },
}

#: A display-health row: ``(label, value, level)``. ``level`` is
#: ``None`` for a plain fact (model, firmware...) and one of
#: ``_HEALTH_STATES`` for a graded one (temperature, fans,
#: self-diagnosis).
HealthRow = tuple[str, str, str | None]


def _display_health() -> dict[str, Any]:
    """Rows for the System Info "Display health" card.

    Built here rather than in the template so the template stays a
    plain loop. Each row is a ``HealthRow``. A field the display
    did not support is left out rather than shown as an error: older
    Sharp/NEC firmware lacks several, and a wall of "not supported"
    would bury the readings that matter. Temperature is the exception:
    it is the one reading people come to this card for, so its absence
    is stated.

    Temperature and fan levels come from ``display_stats`` (thresholds
    and the display's own self-diagnosis codes), the same rule the
    Sentry tags and the GA4 health bucket use.
    """
    try:
        report = diagnostics.get_display_diagnostics()
    except Exception:
        logger.exception('Could not read the display diagnostics report.')
        report = {'backend': 'none', 'data': None}
    backend = str(report.get('backend') or 'none')
    data = report.get('data') or {}
    rows: list[HealthRow] = []
    # Labels of the temperature rows, which get the scale tooltip.
    temperature_labels: set[str] = set()

    def ok(value: Any) -> bool:
        return not (isinstance(value, dict) and 'error' in value)

    def add(label: Any, value: Any, level: str | None = None) -> None:
        if value is None or value == '' or not ok(value):
            return
        rows.append((str(label), str(value), level))

    if isinstance(data, dict) and data:
        power = data.get('power')
        if isinstance(power, str):
            labels = {
                # xgettext needs the context as a literal, so it repeats.
                'on': pgettext('power state', 'On'),  # NOSONAR
                'off': pgettext('power state', 'Off'),
                'standby': pgettext('power state', 'Standby'),
            }
            power = labels.get(power, power)
        add(_('Power'), power)
        add(_('Model'), data.get('model'))
        add(_('Serial number'), data.get('serial_number'))
        firmware = data.get('firmware')
        if isinstance(firmware, list) and firmware:
            add(_('Firmware'), ', '.join(str(f) for f in firmware))
        diag = data.get('self_diagnosis')
        diag_level = display_stats.diagnosis_level(data)
        if isinstance(diag, list) and diag_level is not None:
            add(
                _('Self-diagnosis'),
                '; '.join(
                    str(d.get('text')) for d in diag if isinstance(d, dict)
                ),
                diag_level,
            )
        temperature_labels = _temperature_rows(data, rows)
        # A fan code names one fan, so it marks that fan's row only; the
        # Self-diagnosis row above shows every code.
        faulty_fans = display_stats.diagnosed_fan_faults(data)
        fans = data.get('fans')
        if isinstance(fans, list):
            for f in fans:
                if not isinstance(f, dict):
                    continue
                healthy = (
                    f.get('ok') is True and f.get('fan') not in faulty_fans
                )
                add(
                    _('Fan %(fan)s') % {'fan': f.get('fan')},
                    f.get('status'),
                    'ok' if healthy else 'fail',
                )
        for key, label in (
            ('power_on_hours', _('Power-on hours')),
            ('total_operating_hours', _('Operating hours')),
        ):
            hours = data.get(key)
            if isinstance(hours, int | float):
                add(label, f'{hours:,.1f}')
        _setting_rows(data, add)
        add(_('Input signal'), data.get('timing'))
        add(_('Display IP'), data.get('lan_ip'))
        mac = data.get('lan_mac')
        if isinstance(mac, str):
            # The display reports 74-3A-65-...; show it like the
            # player's own MAC address.
            add(_('Display MAC address'), mac.replace('-', ':').lower())
        add(
            _('Display clock'),
            _display_clock(data, report.get('updated_at')),
        )
    if backend == 'nec':
        # Not part of the report: shown before the first one, and when
        # the display didn't answer it.
        add(_('Clock sync'), _clock_sync_text())
    return {
        'backend': backend,
        'backend_label': _DISPLAY_BACKEND_LABELS.get(backend, backend),
        'rows': rows,
        'has_report': isinstance(data, dict) and bool(data),
        'items': [
            _health_item(row, row[0] in temperature_labels) for row in rows
        ],
        'temp_warn_c': display_stats.TEMP_WARN_C,
        'temp_fail_c': display_stats.TEMP_FAIL_C,
        'updated_at': report.get('updated_at'),
        'error': report.get('error'),
    }


def _display_clock(data: dict[str, Any], updated_at: Any) -> Any:
    """The display's clock from the health report, or from the clock
    check when that read it later: a correction would otherwise show
    the old time until the next report, minutes away."""
    shown = data.get('clock')
    state = display_clock.last()
    checked = _parse_iso(state.get('checked_at'))
    reported = _parse_iso(updated_at)
    reading = state.get('set_to') or state.get('display')
    if (
        checked is None
        or not isinstance(reading, str)
        or (reported is not None and checked <= reported)
    ):
        return shown
    try:
        return datetime.fromisoformat(reading).strftime('%Y-%m-%d %H:%M')
    except ValueError:
        return shown


def _clock_sync_text() -> str:
    """The last display clock check (``lib/display_clock``) in words."""
    from django.contrib.humanize.templatetags.humanize import naturaltime

    if not settings['nec_clock_sync']:
        # xgettext needs the context as a literal, so it repeats.
        return pgettext('feature state', 'Off')  # NOSONAR
    state = display_clock.last()
    checked = _parse_iso(state.get('checked_at'))
    if checked is None:
        return _('Waiting for the first check')
    status = state.get('status')
    corrected = _parse_iso(state.get('corrected_at'))
    drift = state.get('drift_s')
    if status == display_clock.Status.CORRECTED and isinstance(drift, int):
        # Translators: %(when)s is a relative time ("5 minutes ago");
        # %(drift)s is how far off the clock was ("3 min ahead").
        return _('Set %(when)s; it was %(drift)s') % {
            'when': naturaltime(checked),
            'drift': display_clock.describe_drift(drift),
        }
    if status == display_clock.Status.IN_STEP:
        if corrected is not None:
            return _('In step, checked %(checked)s. Last set %(set)s') % {
                'checked': naturaltime(checked),
                'set': naturaltime(corrected),
            }
        return _('In step, checked %(checked)s') % {
            'checked': naturaltime(checked)
        }
    if status == display_clock.Status.WAITING:
        return _('Waiting for this player to get network time')
    if status == display_clock.Status.UNSUPPORTED:
        return _('Not supported by this display')
    return _('Last check failed %(when)s: %(error)s') % {
        'when': naturaltime(checked),
        'error': state.get('error'),
    }


def _display_power_label(value: str | None) -> str | None:
    """The stored display power state in words. ``True``/``False`` are
    the published API values (``str()`` of a bool) and stay as they are
    there; the page says On / Standby. Diagnostic strings pass through.
    """
    return {
        'True': pgettext('power state', 'On'),
        'False': pgettext('power state', 'Standby'),
    }.get(value or '', value)


#: Sharp/NEC picture and sound settings, in the order shown.
_NEC_SETTINGS = (
    ('input', gettext_lazy('Input')),
    ('brightness', gettext_lazy('Brightness')),
    ('volume', gettext_lazy('Volume')),
    ('mute', gettext_lazy('Audio mute')),
    ('screen_mute', gettext_lazy('Screen mute')),
    ('power_save', gettext_lazy('Power save')),
)

#: Compute Module slot settings, in the order shown.
_NEC_COMPUTE_MODULE = (
    ('power_supply', gettext_lazy('Compute Module power')),
    ('auto_power_on', gettext_lazy('Compute Module auto power on')),
    ('monitor_control', gettext_lazy('Monitor control')),
    ('shutdown_signal', gettext_lazy('Shutdown signal')),
    ('ir_signal', gettext_lazy('IR signal')),
    ('watchdog_enable', gettext_lazy('Watchdog timer')),
)

#: NEC's names for the mute settings read as commands ("Unmute"); the
#: card states the setting instead.
_MUTE_STATES = {
    'Mute': pgettext_lazy('feature state', 'On'),
    'Unmute': pgettext_lazy('feature state', 'Off'),
}

#: NEC's Enable/Disable values, stated as the setting's state.
_ENABLE_STATES = {
    'Enable': gettext_lazy('Enabled'),
    'Disable': gettext_lazy('Disabled'),
}


def _setting_value(key: str, setting: Any) -> str | None:
    """A Sharp/NEC setting as the card shows it, or ``None`` to leave
    the row out (an error, or nothing readable).

    necpd reports ``{value, max, text?}``, or for a setting the display
    hides or sets itself, ``{text}`` with ``locked``/``automatic``.
    """
    if not isinstance(setting, dict) or 'error' in setting:
        return None
    text = setting.get('text')
    if isinstance(text, str) and text:
        if key == 'mute' and text in _MUTE_STATES:
            return str(_MUTE_STATES[text])
        return text
    value, maximum = setting.get('value'), setting.get('max')
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if not isinstance(maximum, int) or isinstance(maximum, bool):
        return str(value)
    if maximum == 100:
        return f'{value}%'
    if maximum <= 0:
        return str(value)
    # Translators: a setting's level, e.g. "3 of 10".
    return _('%(value)d of %(max)d') % {'value': value, 'max': maximum}


def _setting_rows(data: dict[str, Any], add: Any) -> None:
    """Picture, sound and Compute Module rows from a Sharp/NEC report."""
    settings = data.get('settings')
    if isinstance(settings, dict):
        for key, label in _NEC_SETTINGS:
            add(label, _setting_value(key, settings.get(key)))
    module = data.get('compute_module')
    if not isinstance(module, dict):
        return
    locked = False
    for key, label in _NEC_COMPUTE_MODULE:
        setting = module.get(key)
        if isinstance(setting, dict) and setting.get('locked'):
            # One row for the whole Service Menu rather than one
            # "hidden" per field.
            locked = True
            continue
        value = _setting_value(key, setting)
        if value in _ENABLE_STATES:
            value = str(_ENABLE_STATES[value])
        add(label, value)
    if locked:
        add(
            _('Compute Module service menu'),
            _('Locked (Setting Lock is on), so its settings are hidden'),
        )


def _temperature_scale() -> str:
    warn = f'{display_stats.TEMP_WARN_C:g}'
    fail = f'{display_stats.TEMP_FAIL_C:g}'
    return _(
        'OK below %(warn)s °C, warning from %(warn)s °C, '
        'failure from %(fail)s °C'
    ) % {'warn': warn, 'fail': fail}


def _health_item(row: HealthRow, is_temperature: bool) -> dict[str, Any]:
    """A row as the template renders it: the state's label and icon,
    and for a temperature the scale it was graded on (as a tooltip)."""
    label, value, level = row
    state = _HEALTH_STATES.get(level) if level else None
    return {
        'label': label,
        'value': value,
        'level': level if state else None,
        'state': state,
        'title': _temperature_scale() if state and is_temperature else '',
    }


def _temperature_rows(data: dict[str, Any], rows: list[HealthRow]) -> set[str]:
    """One row per sensor, at its threshold level raised to any fault
    the display reports itself; or one row saying the display does not
    report temperature (``unsupported``). Returns the labels of the
    rows it added."""
    added: list[HealthRow] = []
    fault = display_stats.diagnosed_level(
        data, display_stats.DIAGNOSTIC_TEMPERATURE_LEVELS
    )
    readings = display_stats.temperature_readings(data)
    for sensor, celsius in readings:
        level = display_stats.worse(
            display_stats.temperature_level(celsius), fault
        )
        added.append(
            (
                _('Temperature sensor %(sensor)s') % {'sensor': sensor},
                f'{celsius} °C',
                level or 'ok',
            )
        )
    if not readings:
        if fault is not None:
            added.append(
                (_('Temperature'), _('Reported by the display'), fault)
            )
        elif 'temperatures' in data:
            added.append(
                (
                    _('Temperature'),
                    _('Not reported by this display'),
                    'unsupported',
                )
            )
    rows.extend(added)
    return {label for label, _value, _level in added}


def system_info() -> dict[str, Any]:
    from django.utils import timezone
    from django.utils.timesince import timesince

    slash = statvfs('/')
    virtual_memory = psutil.virtual_memory()
    disk_total = slash.f_blocks * slash.f_frsize
    disk_free = slash.f_bavail * slash.f_frsize
    disk_used = max(0, disk_total - disk_free)
    uptime = timedelta(seconds=diagnostics.get_uptime())
    # Resolved through anthias_common.board, not device_helper directly:
    # this runs in an unprivileged container that can't read the host's
    # device tree, so the board name arrives via Redis (host_agent).
    device_model, device_model_detail = board.get_device_model_parts()

    anthias_version = diagnostics.get_anthias_version()
    anthias_version_head = diagnostics.get_anthias_version_head()
    anthias_version_meta = diagnostics.get_anthias_version_meta()

    # Pie-friendly breakdown — three slices that sum to total.
    # `available` is what new processes can claim before swapping.
    # The cache slice is shared with /api/v2/info via memory_cache_mib
    # so the two surfaces report the same quantity.
    mem_total = virtual_memory.total >> 20
    mem_used = virtual_memory.used >> 20
    mem_free = virtual_memory.free >> 20
    mem_cache = memory_cache_mib(virtual_memory)

    def _pct(n: int, total: int) -> float:
        return round((n / total) * 100, 1) if total else 0.0

    # Surface all three load-average windows so the System Info card
    # can render trend (1m vs 15m) instead of just a single number.
    # Bars are sized as a fraction of the CPU count — load == nproc
    # means the system is exactly saturated. Cap the headroom at
    # 1.5×nproc so a single runaway process doesn't drown out the
    # baseline. trend ∈ {'up', 'down', 'stable'} drives the arrow.
    cpu_count = os.cpu_count() or 1
    load_raw = diagnostics.get_load_avg()
    load_1m = load_raw['1 min']
    load_5m = load_raw['5 min']
    load_15m = load_raw['15 min']
    load_scale = max(cpu_count * 1.5, max(load_1m, load_5m, load_15m, 0.5))
    if load_15m == 0:
        load_trend = 'stable'
    elif load_1m > load_15m * 1.1:
        load_trend = 'up'
    elif load_1m < load_15m * 0.9:
        load_trend = 'down'
    else:
        load_trend = 'stable'

    def _load_bar(value: float) -> dict[str, float | str]:
        pct = round((value / load_scale) * 100, 1) if load_scale else 0.0
        if value >= cpu_count:
            severity = 'high'
        elif value >= cpu_count * 0.7:
            severity = 'warn'
        else:
            severity = 'ok'
        return {'value': value, 'pct': pct, 'severity': severity}

    # Snapshot the local instant once so iso/offset can't straddle a
    # second boundary, and resolve the active zone name a single time.
    now_local = timezone.localtime(timezone.now())
    tz_name = timezone.get_current_timezone_name()

    return {
        'display_health': _display_health(),
        'loadavg': load_15m,
        'load': {
            'cpu_count': cpu_count,
            'trend': load_trend,
            'windows': [
                (_load_bar(load_1m), _('1 min')),
                (_load_bar(load_5m), _('5 min')),
                (_load_bar(load_15m), _('15 min')),
            ],
        },
        'free_space': filesizeformat(disk_free),
        'disk': {
            'total_human': filesizeformat(disk_total),
            'used_human': filesizeformat(disk_used),
            'free_human': filesizeformat(disk_free),
            'used_pct': _pct(disk_used, disk_total),
            'free_pct': _pct(disk_free, disk_total),
        },
        'memory': {
            'total': mem_total,
            'used': mem_used,
            'free': mem_free,
            'shared': virtual_memory.shared >> 20,
            'buff': virtual_memory.buffers >> 20,
            'available': virtual_memory.available >> 20,
            'cache': mem_cache,
            'used_pct': _pct(mem_used, mem_total),
            'cache_pct': _pct(mem_cache, mem_total),
            'free_pct': _pct(mem_free, mem_total),
        },
        # Surface the low-RAM gate alongside Memory so an operator
        # whose 4K HEVC upload was rejected (or who notices an asset
        # crossfade has degraded into a hard cut) can see *why* on
        # the same screen. ``threshold_mib`` is the same cutoff
        # ``is_low_ram_device`` consults — exposing it keeps the
        # operator from having to spelunk the codebase to learn what
        # qualifies. Compares against psutil's measurement (same
        # /proc/meminfo source host_agent reads) so the page is
        # accurate even if host_agent hasn't published yet.
        'low_ram': {
            'active': virtual_memory.total < LOW_RAM_THRESHOLD_KB * 1024,
            'threshold_mib': LOW_RAM_THRESHOLD_KB >> 10,
        },
        # Full under-voltage detail for the System Info card. The
        # banner (see _power_warning) only carries enough to render
        # the alert; this adds the "power supply is fine" and
        # "this device can't report it" cases, which are worth
        # stating explicitly on a diagnostics page. An operator
        # chasing a glitch needs to know whether we checked and
        # found nothing, or never checked at all.
        'power': _power_state(),
        # Full storage detail, next to Disk usage on purpose: "83% of
        # 32 GB used" and "this card has recorded 6 filesystem errors"
        # are the two halves of one question an operator asks about
        # storage, and splitting them across the page would make the
        # second one findable only by someone who already suspected
        # it.
        'storage': _storage_card(),
        # Uptime as "2 days, 3 hours" via Django's timesince — pass the
        # boot-time so timesince computes against now(). Pass depth=2 so
        # 'X year, Y month' style formats stay readable on long-lived
        # devices instead of the 6-segment default.
        'uptime': {
            'days': uptime.days,
            'hours': round(uptime.seconds / 3600, 2),
            'human': timesince(timezone.now() - uptime, depth=2),
        },
        # The device's own wall clock + active timezone, so an operator
        # can confirm what "now" the scheduler is using (issue #1755).
        # Seeded from the server instant (``iso``) rather than the
        # browser's clock — the whole point is to reveal a *wrong*
        # device clock, which trusting the browser would mask. The
        # offset is formatted +HH:MM for readability.
        'device_time': {
            # Seconds precision: microseconds from isoformat() aren't
            # parsed by every JS Date.parse() engine, and a NaN seed
            # would leave the live clock never starting.
            'iso': now_local.isoformat(timespec='seconds'),
            # Raw IANA id for the JS Intl formatter (data-timezone)...
            'timezone': tz_name,
            # ...and a humanised version for the visible sub-label.
            'timezone_label': tz_name.replace('_', ' '),
            'offset': format_utc_offset(now_local),
        },
        'display_power': _display_power_label(_redis.get('display_power')),
        'display_power_problem': diagnostics.get_display_power_problem(),
        'resolution': _resolved_resolution(),
        'device_model': device_model,
        'device_model_detail': device_model_detail,
        'device_illustration': device_helper.get_device_illustration(
            device_model
        ),
        'anthias_version': anthias_version,
        'anthias_version_head': anthias_version_head,
        'anthias_version_meta': anthias_version_meta,
        'mac_address': get_node_mac_address(),
        'host_user': getenv('HOST_USER'),
    }


_DATE_FORMAT_OPTIONS = (
    ('mm/dd/yyyy', gettext_lazy('month/day/year')),
    ('dd/mm/yyyy', gettext_lazy('day/month/year')),
    ('yyyy/mm/dd', gettext_lazy('year/month/day')),
    ('mm-dd-yyyy', gettext_lazy('month-day-year')),
    ('dd-mm-yyyy', gettext_lazy('day-month-year')),
    ('yyyy-mm-dd', gettext_lazy('year-month-day')),
    ('mm.dd.yyyy', gettext_lazy('month.day.year')),
    ('dd.mm.yyyy', gettext_lazy('day.month.year')),
    ('yyyy.mm.dd', gettext_lazy('year.month.day')),
)

# Python weekday numbering (Monday=0 ... Sunday=6), matching what
# lib/display_power.py parses and what datetime.weekday() returns.
_WEEKDAY_OPTIONS = (
    (0, gettext_lazy('Mon')),
    (1, gettext_lazy('Tue')),
    (2, gettext_lazy('Wed')),
    (3, gettext_lazy('Thu')),
    (4, gettext_lazy('Fri')),
    (5, gettext_lazy('Sat')),
    (6, gettext_lazy('Sun')),
)


@functools.lru_cache(maxsize=1)
def _timezone_options() -> tuple[tuple[str, str | Promise], ...]:
    """(value, label) pairs for the Settings timezone dropdown.

    Leading blank entry ("System default") defers to
    resolve_time_zone() — TZ env, then /etc/timezone, then UTC. The
    rest is the sorted IANA zone list; on balena the host is always
    UTC, so this dropdown is the only way to schedule/display in local
    time there. Cached — the set is fixed for the life of the process.
    """
    # Value stays the real IANA id (what Django/Intl need); the label
    # humanises the underscore so options read "America/New York".
    zones = sorted(zoneinfo.available_timezones())
    # Lazy: the tuple is cached for the process, the label must still
    # follow each request's language.
    return (('', gettext_lazy('System default')),) + tuple(
        (z, z.replace('_', ' ')) for z in zones
    )


def device_settings() -> dict[str, Any]:
    """Form values + dropdown choices for /settings.

    Pulls from the live settings object (no API hop). Adds the
    page-only state the React component used to track:
    `has_saved_basic_auth` (whether to show the Current Password
    field), `is_pi5` (whether to hide the 3.5mm jack option), and
    the choice tuples for the auth_backend / date_format dropdowns.
    """
    from anthias_server.lib.auth import _persisted_operator, operator_username

    settings.load()
    # parse_cpu_info() returns Mapping[str, int | str] per its stub, so
    # cast to str before substring-checking against the Pi 5 model name —
    # mypy refuses `'X' in (int|str)` even though str-len-check works.
    device_model = str(device_helper.parse_cpu_info().get('model') or '')

    # ``has_saved_basic_auth`` keys the "Current password" field on the
    # settings page. It needs to be true any time the device has a
    # persisted operator User row — whether or not auth is currently
    # enabled — because re-enabling auth requires proving knowledge
    # of the existing password (see the ``apply_auth_settings``
    # privilege-escalation guard). Hiding the field when auth is
    # disabled but a User exists would mask the field the operator is
    # required to fill in to make the form succeed.
    has_persisted_operator = _persisted_operator() is not None

    return {
        'player_name': settings['player_name'],
        'default_duration': settings['default_duration'],
        'default_streaming_duration': settings['default_streaming_duration'],
        'audio_output': settings['audio_output'],
        'date_format': settings['date_format'],
        'timezone': settings['timezone'],
        'auth_backend': settings['auth_backend'],
        'username': operator_username(),
        'show_splash': settings['show_splash'],
        'default_assets': settings['default_assets'],
        'shuffle_playlist': settings['shuffle_playlist'],
        'skip_deactivated_asset': settings['skip_deactivated_asset'],
        'use_24_hour_clock': settings['use_24_hour_clock'],
        'debug_logging': settings['debug_logging'],
        'prefer_dark_mode': settings['prefer_dark_mode'],
        'verify_ssl': settings['verify_ssl'],
        'controller_mode': settings['controller_mode'],
        # Clamp on the read side so a stale conf value (e.g. an
        # old 45 from a hand-edit) doesn't leave the dropdown with no
        # ``selected`` option — the template's {% if screen_rotation
        # == 0 %} ladder picks 0° in that case, matching the
        # viewer's runtime clamp (Copilot review of #2882).
        'screen_rotation': clamp_screen_rotation(settings['screen_rotation']),
        # Auth-form chrome
        'has_saved_basic_auth': has_persisted_operator
        or settings['auth_backend'] == 'auth_basic',
        # Hide the 3.5mm jack option on Pi 5 — the jack moved off-board
        # on that revision (matches the React audio-output dropdown).
        'is_pi5': 'Raspberry Pi 5' in device_model,
        'date_format_options': _DATE_FORMAT_OPTIONS,
        'timezone_options': _timezone_options(),
        # Render-time gate for the experimental CEC display-power
        # buttons. cec_available() reads a single Redis key the viewer
        # publishes at startup — not a device probe and not a round trip
        # to the viewer — so it stays cheap enough to call on every
        # settings render.
        'cec_available': diagnostics.cec_available(),
        'display_power_problem': diagnostics.get_display_power_problem(),
        # Input switching and channel keys exist only on the CEC
        # backend; volume and mute on CEC and Sharp/NEC.
        'display_remote_keys_available': (
            diagnostics.display_control_backend() == 'cec'
        ),
        'display_volume_available': diagnostics.volume_keys_available(),
        'remote_volume_buttons': (
            ('down', 'ti-volume-2', _('Volume down')),
            ('up', 'ti-volume', _('Volume up')),
            ('mute', 'ti-volume-3', _('Mute / unmute')),
        ),
        'remote_channel_buttons': (
            ('down', 'ti-chevron-down', _('Channel down')),
            ('up', 'ti-chevron-up', _('Channel up')),
        ),
        # The schedule is NOT gated on cec_available(): when no CEC
        # display answers it falls back to the viewer's local blanking,
        # so it is useful on boards with a plain monitor too.
        'display_power_schedule_enabled': settings[
            'display_power_schedule_enabled'
        ],
        'display_power_on_time': settings['display_power_on_time'],
        'display_power_off_time': settings['display_power_off_time'],
        # Parsed with the same helper the beat uses. An inline
        # comprehension here had the opposite empty-input behaviour —
        # it rendered *zero* days checked where parse_days reads the
        # same value as *every* day, so the settings page would show a
        # schedule running on no days while it actually ran daily.
        'display_power_days': sorted(
            display_power.parse_days(settings['display_power_days'])
        ),
        'weekday_options': _WEEKDAY_OPTIONS,
    }


def assets() -> dict[str, Any]:
    """Active + inactive asset lists for /.

    Partition matches what the operator can change directly from the
    home page: `is_enabled` (the Activity toggle in the row) AND
    NOT `is_processing` (transient upload-in-progress state). The
    stricter `Asset.is_active()` predicate also factors in the date
    range and the day-of-week / time-of-day window — that's what
    the scheduler/viewer use to decide what to play right now, but
    using it here would yank a row out of the Active section just
    because today's weekday isn't in the asset's play_days, and the
    operator would have no way to flip it back without editing the
    schedule. React's UI used the same operator-facing split.
    """
    from anthias_server.app.models import Asset

    qs = Asset.objects.all()
    active: list[Asset] = []
    inactive: list[Asset] = []
    for asset in qs:
        if asset.is_enabled and not asset.is_processing:
            active.append(asset)
        else:
            inactive.append(asset)
    active.sort(key=lambda a: a.play_order)
    inactive.sort(key=lambda a: a.play_order)
    from anthias_server.app.models import (
        IDLE_TIMEOUT_S_DEFAULT,
        IDLE_TIMEOUT_S_MAX,
        IDLE_TIMEOUT_S_MIN,
        REFRESH_INTERVAL_S_MAX,
    )

    return {
        'active_assets': active,
        'inactive_assets': inactive,
        # Render the auto-refresh input's ``max`` attribute from the
        # same constant the v2 serializer / form handler use, so the
        # client-side and server-side caps can't drift.
        'refresh_interval_s_max': REFRESH_INTERVAL_S_MAX,
        'idle_timeout_s_min': IDLE_TIMEOUT_S_MIN,
        'idle_timeout_s_max': IDLE_TIMEOUT_S_MAX,
        'idle_timeout_s_default': IDLE_TIMEOUT_S_DEFAULT,
    }


def integrations() -> dict[str, Any]:
    data: dict[str, Any] = {'is_balena': is_balena_app()}
    if data['is_balena']:
        data.update(
            {
                'balena_device_id': getenv('BALENA_DEVICE_UUID'),
                'balena_app_id': getenv('BALENA_APP_ID'),
                'balena_app_name': getenv('BALENA_APP_NAME'),
                'balena_supervisor_version': getenv(
                    'BALENA_SUPERVISOR_VERSION'
                ),
                'balena_host_os_version': getenv('BALENA_HOST_OS_VERSION'),
                'balena_device_name_at_init': getenv(
                    'BALENA_DEVICE_NAME_AT_INIT'
                ),
            }
        )
    return data
