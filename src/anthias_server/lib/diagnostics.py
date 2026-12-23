#!/usr/bin/env python

import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import redis.exceptions

from anthias_common import device_helper, utils

# Re-exported from ``anthias_common.version`` (the ``as`` form marks
# this as an explicit re-export so it stays importable from the old
# diagnostics path without a lint suppression). Layer-agnostic code
# imports it from ``anthias_common.version`` directly.
from anthias_common.version import (
    get_anthias_release as get_anthias_release,  # noqa: PLC0414
)
from anthias_server.lib import cec, cec_client, display_errors

logger = logging.getLogger(__name__)

# Display power runs on the kernel CEC uABI (see ``lib/cec.py``), not
# libcec. The functions below are a thin translation layer: they exist
# only to keep the *wire* shape the v2 System Info API has always had.
#
# ``get_display_power`` returns ``str | bool`` for completed polls. The v2 ``/info``
# endpoint exposes ``display_power`` as ``string | null``, so external
# clients already parse ``'True'``/``'False'`` alongside diagnostic
# strings. Anthias never breaks a published API version, so the values
# below are deliberately unchanged from the libcec era even though the
# mechanism underneath is completely different.

#: Adapter present but nothing reachable through it — either no CEC
#: link at all (nothing plugged in, or the sink's EDID carries no CEC
#: block) or a link with nothing that answers. Both are the normal
#: state for a plain desktop monitor, which is a large share of
#: signage installs, so neither is reported as a fault (GH #3267).
_NO_DISPLAY = 'No CEC display detected'

#: More than one display is attached and they disagree about power
#: state. Only reachable now that operations fan out across every
#: adapter instead of picking one.
_MIXED = 'Mixed'

#: The only value here that actually means "something is wrong".
_CEC_ERROR = 'CEC error'

_STATUS_TO_LEGACY: dict[cec.PowerStatus, str | bool] = {
    cec.PowerStatus.ON: True,
    cec.PowerStatus.STANDBY: False,
    cec.PowerStatus.NO_ADAPTER: 'No CEC adapter',
    cec.PowerStatus.NO_LINK: _NO_DISPLAY,
    cec.PowerStatus.NO_PEER: _NO_DISPLAY,
    cec.PowerStatus.UNKNOWN: _MIXED,
    # A display that is warming up or shutting down is not a fault. The
    # module-level aggregate currently folds this into UNKNOWN, but
    # CecAdapter.power_status() returns it directly, so mapping it here
    # stops a future caller reporting a healthy TV as broken.
    cec.PowerStatus.TRANSITIONING: 'Transitioning',
    # "We could not ask" — the node would not open, an ioctl failed, or
    # we could not claim a place on the bus. Kept distinct from
    # _NO_DISPLAY on purpose: only this one is a fault.
    cec.PowerStatus.ERROR: _CEC_ERROR,
}

#: The same readings for a Sharp/NEC display. That backend is new, so
#: no client depends on its strings; naming CEC for a display reached
#: over its serial port or LAN would send support down the wrong path.
_NEC_ERROR = 'Sharp/NEC error'
_NEC_NO_DISPLAY = 'No Sharp/NEC display detected'


def _vendor_table(
    no_display: str, error: str
) -> dict[cec.PowerStatus, str | bool]:
    return {
        **_STATUS_TO_LEGACY,
        cec.PowerStatus.NO_ADAPTER: no_display,
        cec.PowerStatus.NO_LINK: no_display,
        cec.PowerStatus.NO_PEER: no_display,
        cec.PowerStatus.ERROR: error,
    }


_NEC_STATUS_TO_LEGACY = _vendor_table(_NEC_NO_DISPLAY, _NEC_ERROR)

#: Samsung and LG likewise get their own strings.
_VENDOR_LEGACY: dict[str, tuple[dict[cec.PowerStatus, str | bool], str]] = {
    'nec': (_NEC_STATUS_TO_LEGACY, _NEC_ERROR),
    'samsung': (
        _vendor_table('No Samsung display detected', 'Samsung error'),
        'Samsung error',
    ),
    'lg': (
        _vendor_table('No LG display detected', 'LG error'),
        'LG error',
    ),
}


def get_display_power() -> str | bool | None:
    """Power state of the attached display(s), aggregated over every port.

    ``None`` defers the poll without changing the cached state or problem.
    ``True``/``False`` mean every display that answered is on / in
    standby. Anything else is a diagnostic string — see
    ``_STATUS_TO_LEGACY``.

    Unlike the libcec implementation this replaced, there is no
    subprocess, no 10s timeout and no core-dump workaround: the kernel
    ioctls that back this answered in 0.0-0.1ms on every board in the
    testbed fleet, and a transmit to an unresponsive monitor NACKs in
    well under a second.
    """
    # The CEC strings are a published API value and stay as they were;
    # only a device the viewer reports as Sharp/NEC, Samsung or LG gets
    # its own.
    table, error = _VENDOR_LEGACY.get(
        cec_client.backend() or '', (_STATUS_TO_LEGACY, _CEC_ERROR)
    )
    try:
        status, reply = cec_client.power_reading()
    except cec_client.ViewerUnavailableError as exc:
        # The viewer owns the hardware; if it did not answer we know
        # nothing about the display. Reported as an error rather than
        # "no display", because this one really is a fault.
        logger.warning('Display power query failed: %s', exc)
        _record_power_problem(exc.message())
        return error
    if reply.get('deferred'):
        return None
    problem = display_errors.from_reply(reply)
    _record_power_problem(str(problem) if problem else '')
    return table.get(status, error)


#: Redis key holding why the last power query failed, in plain words.
#: Beside ``display_power``, whose strings are part of the API.
DISPLAY_POWER_PROBLEM_KEY = 'display_power_problem'


def _record_power_problem(message: str) -> None:
    try:
        r = utils.connect_to_redis()
        if message:
            r.set(DISPLAY_POWER_PROBLEM_KEY, message, ex=3600)
        else:
            r.delete(DISPLAY_POWER_PROBLEM_KEY)
    except (redis.exceptions.RedisError, OSError) as exc:
        logger.warning('Could not record the display problem: %s', exc)


def get_display_power_problem() -> str:
    """Why the last power query failed, or an empty string."""
    if not cec_available():
        return ''
    raw = utils.connect_to_redis().get(DISPLAY_POWER_PROBLEM_KEY)
    return raw if isinstance(raw, str) else ''


def set_display_power(on: bool) -> tuple[bool, str]:
    """Turn the attached display(s) on or off over CEC.

    Fans out to **every** adapter with a live link rather than picking
    one. A device can have more than one display attached (two HDMI
    ports on a Pi 4/5, more on x86), and powering down only the first
    would leave the other lit.

    Returns ``(ok, message)`` for direct surfacing to the operator as a
    toast, and stays synchronous on purpose so a failed command is not
    silent.
    """
    verb = 'on' if on else 'off'
    try:
        acknowledged, attempted = cec_client.set_power(on)
    except (
        cec_client.ViewerUnavailableError,
        cec_client.DisplayCommandError,
    ) as exc:
        return False, f'Display turn-{verb} failed. {exc.message()}'

    _record_power_problem('')
    if not attempted:
        return False, (
            f'Display turn-{verb} failed: no CEC link on any HDMI port.'
        )
    if not acknowledged:
        return False, f'Display turn-{verb} was not acknowledged.'
    if acknowledged < attempted:
        return True, (
            f'Display turn-{verb} sent to {acknowledged} of {attempted} '
            f'displays; the rest did not respond.'
        )
    plural = 'display' if attempted == 1 else 'displays'
    return True, f'Display turn-{verb} command sent to {attempted} {plural}.'


#: Backends with no input switching or channel keys.
NO_REMOTE_KEYS_BACKENDS = ('nec', 'samsung', 'lg')

NO_REMOTE_KEYS_MESSAGE = (
    'Input switching and channel keys are only available over '
    'HDMI-CEC, not under Sharp/NEC, Samsung or LG control.'
)

#: Backends with no volume or mute: CEC presses the keys, Sharp/NEC
#: sets the level.
NO_VOLUME_KEYS_BACKENDS = ('samsung', 'lg')

NO_VOLUME_KEYS_MESSAGE = (
    'Volume and mute are only available over HDMI-CEC or Sharp/NEC '
    'control, not under Samsung or LG control.'
)

VOLUME_KEYS = frozenset(cec.VOLUME_ACTIONS.values())


def remote_key_refusal(key: cec.RemoteKey | None = None) -> str | None:
    """Why the active backend can't press ``key``, or ``None`` if it
    can. ``None`` for ``key`` asks about input switching.

    A gate in front of the viewer, so an unsupported request is
    refused at once instead of travelling to the viewer and back.
    """
    backend = display_control_backend()
    if key in VOLUME_KEYS:
        if backend in NO_VOLUME_KEYS_BACKENDS:
            return NO_VOLUME_KEYS_MESSAGE
        return None
    if backend in NO_REMOTE_KEYS_BACKENDS:
        return NO_REMOTE_KEYS_MESSAGE
    return None


def volume_keys_available() -> bool:
    """Whether the active backend has volume and mute, for the
    settings page."""
    backend = display_control_backend()
    return backend != 'none' and backend not in NO_VOLUME_KEYS_BACKENDS


#: Toast wording per key: ``(label, what happened)``.
_KEY_WORDING = {
    cec.RemoteKey.VOLUME_UP: ('Volume up', 'turned up'),
    cec.RemoteKey.VOLUME_DOWN: ('Volume down', 'turned down'),
    cec.RemoteKey.MUTE: ('Mute', 'toggled mute'),
    cec.RemoteKey.CHANNEL_UP: ('Channel up', 'changed channel'),
    cec.RemoteKey.CHANNEL_DOWN: ('Channel down', 'changed channel'),
}


def press_display_key(key: cec.RemoteKey) -> tuple[bool, str]:
    """Press a volume or channel key through the active backend.

    Over HDMI-CEC the key goes to every display with a live link:
    volume keys to a soundbar or AV receiver when one answers on the
    bus, otherwise to the TV; channel keys to the TV. CEC reports
    neither the volume nor the channel back, so success means the key
    was acknowledged, not that anything changed: some TVs ignore these
    keys from a playback device, and a channel key only does something
    while the TV shows its own tuner.

    Under Sharp/NEC control the volume keys step the display's volume
    level by one and mute toggles its audio mute; there are no channel
    keys. Returns ``(ok, message)`` like :func:`set_display_power`,
    with the same wording for both backends.
    """
    key = cec.RemoteKey(key)
    label, done = _KEY_WORDING[key]
    return _command_outcome(
        label,
        done,
        lambda: cec_client.press_key(key),
        NO_VOLUME_KEYS_MESSAGE if key in VOLUME_KEYS else None,
    )


def switch_display_input() -> tuple[bool, str]:
    """Turn the display(s) on and switch them to the Anthias input
    (HDMI-CEC One Touch Play).

    Returns ``(ok, message)`` like :func:`set_display_power`. Success
    means the TV acknowledged the wake-up and no device rejected the
    ``<Active Source>`` broadcast; CEC does not confirm the switch, and
    some TVs ignore it (see the PR notes on hardware validation).
    """
    return _command_outcome(
        'Switch to Anthias', 'switched input', cec_client.switch_input
    )


def _command_outcome(
    label: str,
    done: str,
    command: Callable[[], tuple[int, int]],
    unsupported: str | None = None,
) -> tuple[bool, str]:
    try:
        acknowledged, attempted = command()
    except cec_client.UnsupportedOperationError:
        return (
            False,
            f'{label} failed. {unsupported or NO_REMOTE_KEYS_MESSAGE}',
        )
    except (
        cec_client.ViewerUnavailableError,
        cec_client.DisplayCommandError,
    ) as exc:
        return False, f'{label} failed. {exc.message()}'
    if not attempted:
        return False, f'{label} failed: no CEC link on any HDMI port.'
    if not acknowledged:
        return False, f'{label} was not acknowledged.'
    if acknowledged < attempted:
        return True, (
            f'{label} sent to {acknowledged} of {attempted} displays; '
            f'the rest did not respond.'
        )
    return True, f'{label}: {done} on {_displays(attempted)}.'


def _displays(count: int) -> str:
    return '1 display' if count == 1 else f'{count} displays'


def cec_available() -> bool:
    """Whether this device has any CEC adapter at all.

    Render-time gate for the settings controls and a fast-fail for the
    REST endpoint. It answers "is there hardware worth showing controls
    for", **not** "will CEC work here" — no device-node probe can answer
    the latter, because it depends on the peer display (GH #3267).

    The answer comes from a Redis fact the viewer publishes at startup,
    because the viewer is the only container that can see ``/dev/cec*``
    (see ``lib/cec_client``). Reading a key keeps this cheap enough for
    every settings render.

    ``/dev/vchiq`` is deliberately not consulted. That node was only ever
    meaningful to libcec, which is gone; on a mainline-KMS kernel libcec
    could not use it anyway (``No default adapter found``, measured at
    0.07s).
    """
    return cec_client.available()


#: Redis key holding the last display health report (JSON), written by
#: the ``refresh_display_diagnostics`` celery task.
DISPLAY_DIAGNOSTICS_KEY = 'display_diagnostics'
DISPLAY_DIAGNOSTICS_TTL_S = 3600


def display_control_backend() -> str:
    """``cec``, ``nec``, ``samsung``, ``lg`` or ``none`` — see
    ``lib/display_backend``."""
    return cec_client.backend() or 'none'


def no_display_control_message() -> str:
    """Why the display can't be switched, for the configured backend.

    Shown when :func:`cec_available` is false. Names what the operator
    chose under Display control, so a device set to Sharp/NEC is not
    told it lacks an HDMI-CEC adapter.
    """
    from anthias_server.settings import settings

    mode = str(settings['display_control'] or 'auto').strip().lower()
    if mode == 'nec':
        return (
            'No Sharp/NEC display answered on this device. Check the '
            "display's monitor control setting, and Display control in "
            'Settings.'
        )
    if mode == 'samsung':
        return (
            'No Samsung display answered on this device. Check the '
            "display's MDC connection and ID, and Display control in "
            'Settings.'
        )
    if mode == 'lg':
        return (
            'No LG display answered on this device. Check the cable, the '
            "display's Set ID, and Display control in Settings."
        )
    if mode == 'cec':
        return 'No HDMI-CEC adapter detected on this device.'
    return (
        'No HDMI-CEC adapter or Sharp/NEC, Samsung or LG display detected '
        'on this device.'
    )


def refresh_display_diagnostics() -> dict[str, Any] | None:
    """Ask the viewer for the display's health report and cache it.

    Only a Sharp/NEC display has health to report; on any other backend
    the cached report is cleared and ``None`` returned, so a device that
    moved from a Sharp/NEC display to a TV does not keep showing the old
    one. The viewer bounds the work (``cec_client.DIAGNOSTICS_TIMEOUT_MS``).
    A snapshot a power request cancelled keeps the previous report: the
    display is fine, and a power command is not a reason to blank its
    health.
    """
    r = utils.connect_to_redis()
    backend = display_control_backend()
    if backend != 'nec':
        r.delete(DISPLAY_DIAGNOSTICS_KEY)
        return None
    report: dict[str, Any] = {
        'backend': backend,
        'updated_at': datetime.now(UTC).isoformat(),
    }
    try:
        reply = cec_client.diagnostics()
    except cec_client.ViewerUnavailableError as exc:
        report['error'] = exc.message()
    else:
        if reply.get('backend') != backend:
            r.delete(DISPLAY_DIAGNOSTICS_KEY)
            return None
        if reply.get('preempted'):
            cached = get_display_diagnostics()
            return cached if 'updated_at' in cached else None
        if 'data' in reply:
            report['data'] = reply['data']
        else:
            report['error'] = str(
                display_errors.from_reply(reply)
                or display_errors.describe(backend, '')
            )
    r.set(
        DISPLAY_DIAGNOSTICS_KEY,
        json.dumps(report),
        ex=DISPLAY_DIAGNOSTICS_TTL_S,
    )
    return report


def get_display_diagnostics() -> dict[str, Any]:
    """The cached health report, or an empty one.

    ``backend`` is always present. ``data`` is the report the display
    gave (``lib/necpd``), ``error`` why there is none, and
    ``updated_at`` when it was read. Without a cached report (another
    backend, or the first refresh is still due) only ``backend`` and
    ``data: None`` are returned.
    """
    backend = display_control_backend()
    if backend != 'nec':
        return {'backend': backend, 'data': None}
    raw = utils.connect_to_redis().get(DISPLAY_DIAGNOSTICS_KEY)
    if raw:
        try:
            report = json.loads(raw)
        except ValueError:
            logger.warning('Ignoring a malformed display diagnostics report')
        else:
            if isinstance(report, dict) and report.get('backend') == backend:
                return report
    return {'backend': backend, 'data': None}


def get_uptime() -> float:
    with open('/proc/uptime', 'r') as f:
        uptime_seconds = float(f.readline().split()[0])

    return uptime_seconds


def get_load_avg() -> dict[str, float]:
    """
    Returns load average rounded to two digits.
    """

    load_avg: dict[str, float] = {}
    get_load_avg = os.getloadavg()

    load_avg['1 min'] = round(get_load_avg[0], 2)
    load_avg['5 min'] = round(get_load_avg[1], 2)
    load_avg['15 min'] = round(get_load_avg[2], 2)

    return load_avg


def get_git_branch() -> str | None:
    return os.getenv('GIT_BRANCH')


def get_git_short_hash() -> str | None:
    return os.getenv('GIT_SHORT_HASH')


def get_git_hash() -> str | None:
    return os.getenv('GIT_HASH')


# Treat both as the project's release line — `master` is upstream's
# convention; `main` is the GitHub default for forks. Either resolves
# to "no branch suffix on the version label".
_RELEASE_BRANCHES = frozenset({'master', 'main'})


def get_anthias_version_head() -> str:
    """The primary version line — ``v{calver}``. Returns ``''`` only
    when ``get_anthias_release()`` finds neither the installed package
    metadata nor the repo-root pyproject.toml (i.e. the running code
    is detached from both its install record and its source tree —
    in practice, never on a real device or CI runner)."""
    release = get_anthias_release()
    return f'v{release}' if release else ''


def get_anthias_version_meta() -> str:
    """The de-emphasised git-meta line — ``(short_hash[, branch])``
    when the env vars are present, empty otherwise. Branch is
    suppressed on master/main since operators don't need to be told
    they're on the release line.

    Rendered on its own row under the version head in the System Info
    template, in a smaller, muted font.
    """
    short_hash = get_git_short_hash()
    branch = get_git_branch()
    parts: list[str] = []
    if short_hash:
        parts.append(short_hash)
    if branch and branch not in _RELEASE_BRANCHES:
        parts.append(branch)
    return f'({", ".join(parts)})' if parts else ''


def get_anthias_version() -> str:
    """The combined label, used by the v2 info API so external clients
    get a single human-readable string.

    Format:
      - on master/main:   ``v2026.5.0 (08c26f3)``
      - on a feature/PR branch: ``v2026.5.0 (08c26f3, vanilla-django)``
      - if either piece is missing (e.g. host run with no GIT_BRANCH
        env var):
            * just release:       ``v2026.5.0``
            * just git, no release: ``(08c26f3)`` / ``(08c26f3, branch)``

    Replaces the old ``{branch}@{hash}`` shape so the operator sees a
    real release number first instead of "vanilla-django@08c26f3".
    """
    head = get_anthias_version_head()
    meta = get_anthias_version_meta()
    return f'{head} {meta}'.strip() if head and meta else (head or meta)


def try_connectivity() -> list[str]:
    urls = [
        'http://www.google.com',
        'http://www.bbc.co.uk',
        'https://www.google.com',
        'https://www.bbc.co.uk',
    ]
    result = []
    for url in urls:
        if utils.url_fails(url):
            result.append(f'{url}: Error')
        else:
            result.append(f'{url}: OK')
    return result


def get_utc_isodate() -> str:
    return datetime.now(UTC).isoformat()


def get_debian_version() -> str:
    debian_version = '/etc/debian_version'
    if os.path.isfile(debian_version):
        with open(debian_version, 'r') as f:
            for line in f:
                return str(line).strip()
        return 'Unable to get Debian version.'
    else:
        return 'Unable to get Debian version.'


def get_raspberry_code() -> int | str:
    return device_helper.parse_cpu_info().get('hardware', 'Unknown')


def get_raspberry_model() -> int | str:
    return device_helper.parse_cpu_info().get('model', 'Unknown')
