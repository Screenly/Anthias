import json
import logging
import os
import secrets
import string
from collections import Counter

from celery.exceptions import SoftTimeLimitExceeded
from requests import exceptions
from requests import post as requests_post

from anthias_common import display_stats, touch_stats
from anthias_common.device_helper import parse_cpu_info
from anthias_common.utils import connect_to_redis, is_balena_app, is_ci
from anthias_common.version import get_anthias_release
from anthias_server.app.models import (
    Asset,
    DeviceIdentity,
    is_interactive,
)
from anthias_server.lib.diagnostics import get_git_branch, get_git_short_hash
from anthias_server.settings import settings

logger = logging.getLogger(__name__)

ANALYTICS_MEASURE_ID = 'G-S3VX8HTPK7'
ANALYTICS_API_SECRET = 'G8NcBpRIS9qBsOj3ODK8gw'
ANALYTICS_URL = 'https://www.google-analytics.com/mp/collect'
ANALYTICS_TIMEOUT = 5

# celery-beat runs with the in-memory scheduler (--scheduler
# celery.beat.Scheduler in docker-compose.yml.tmpl), so the daily
# interval resets on every container restart. The cooldown lives in
# the persisted Redis volume so devices that reboot frequently still
# emit at most one telemetry event per 24h.
TELEMETRY_COOLDOWN_TTL = 60 * 60 * 24
TELEMETRY_COOLDOWN_KEY = 'telemetry-cooldown'
# Where devices set up before ``DeviceIdentity`` kept their id. Read to
# carry it over, and kept in step with the database so a rollback to an
# image that reads it from here still reports the same id.
LEGACY_DEVICE_ID_KEY = 'device_id'
DEVICE_ID_LENGTH = 15

r = connect_to_redis()


def _new_device_id() -> str:
    return ''.join(
        secrets.choice(string.ascii_lowercase + string.digits)
        for _ in range(DEVICE_ID_LENGTH)
    )


def get_device_id() -> str:
    """This device's telemetry id, created on first use.

    Stored in the database (``DeviceIdentity``). A device that already
    has an id in Redis keeps it, so the upgrade doesn't make GA4 count
    it as a new device.
    """
    row = DeviceIdentity.objects.filter(pk=DeviceIdentity.SINGLETON_PK).first()
    legacy = _legacy_device_id()
    if row is None:
        row, _ = DeviceIdentity.objects.get_or_create(
            pk=DeviceIdentity.SINGLETON_PK,
            defaults={'device_id': legacy or _new_device_id()},
        )
    if legacy != row.device_id:
        _mirror_legacy_device_id(row.device_id)
    return row.device_id


def _legacy_device_id() -> str | None:
    try:
        return r.get(LEGACY_DEVICE_ID_KEY)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('legacy device id lookup failed: %s', exc)
        return None


def _mirror_legacy_device_id(device_id: str) -> None:
    """Best effort: a Redis fault only costs the rollback case, so it
    must not stop the id being sent."""
    try:
        r.set(LEGACY_DEVICE_ID_KEY, device_id)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('legacy device id mirror failed: %s', exc)


# Asset mimetypes counted individually in the payload. Anything outside
# this set still rolls into asset_count via the total.
ASSET_MIMETYPES = ('image', 'video', 'webpage')


def _get_asset_counts() -> dict[str, int]:
    try:
        rows = Asset.objects.filter(is_enabled=True).values_list(
            'mimetype', flat=True
        )
        counts = Counter(rows)
    except SoftTimeLimitExceeded:
        # Same trap as ``cec_client.available``: the blanket arm below
        # would swallow celery's one soft-limit delivery, leaving
        # ``send_telemetry_task``'s handler unreachable and the task to
        # run on into the hard limit and a SIGKILLed pool child
        # (ANTHIAS-A / 9 / B). Degrading to zeros is the right answer for
        # a DB fault, not for "stop what you are doing".
        raise
    except Exception as exc:
        # Telemetry must never crash the worker — DB unreachable, table
        # missing pre-migrate, etc., all degrade to zeros.
        logger.debug('asset count query failed: %s', exc)
        counts = Counter()

    result: dict[str, int] = {'asset_count': sum(counts.values())}
    for mt in ASSET_MIMETYPES:
        result[f'asset_{mt}_count'] = counts.get(mt, 0)
    return result


def _touch_setup() -> dict[str, object]:
    """Whether touch is set up on this screen (SIRI-2498)."""
    try:
        interactive = sum(
            1
            for metadata in Asset.objects.filter(
                is_enabled=True, mimetype='webpage'
            ).values_list('metadata', flat=True)
            if is_interactive(metadata)
        )
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('interactive asset count failed: %s', exc)
        interactive = 0
    try:
        home_set = Asset.objects.filter(touch_home=True).exists()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('touch home lookup failed: %s', exc)
        home_set = False
    try:
        attached = touch_stats.touchscreen_attached(r)
    except Exception as exc:
        logger.debug('touchscreen lookup failed: %s', exc)
        attached = False
    return {
        'asset_interactive_count': interactive,
        'touchscreen_attached': attached,
        'touch_home_set': home_set,
    }


def _touch_snapshot() -> dict[str, int]:
    try:
        return touch_stats.snapshot(r)
    except Exception as exc:
        logger.debug('touch stats read failed: %s', exc)
        return {}


def _touch_activity_event(stats: dict[str, int]) -> dict[str, object] | None:
    """What visitors did with touch since the last report: how many
    used an interactive page and for how long. Only counts."""
    if not any(stats.values()):
        return None
    return {
        'name': 'touch_activity',
        'params': {f'touch_{name}': value for name, value in stats.items()},
    }


def _display_snapshot() -> tuple[dict[str, str], dict[str, int]]:
    """``(selection and identity, counters)`` the viewer recorded
    (``anthias_common.display_stats``); empty on a Redis fault."""
    try:
        return display_stats.info(r), display_stats.snapshot(r)
    except Exception as exc:
        logger.debug('display stats read failed: %s', exc)
        return {}, {}


def _display_control_event(
    info: dict[str, str], stats: dict[str, int]
) -> dict[str, object] | None:
    """Which display-control backend runs and how it has been doing
    since the last report. Low-cardinality values only: no serial
    number, address, host name, device path or monitor ID. ``None``
    when the viewer has recorded nothing (it never selected a backend
    and no counter moved)."""
    counters = {name: stats.get(name, 0) for name in display_stats.COUNTERS}
    if not info and not any(counters.values()):
        return None
    params: dict[str, object] = {
        name: info.get(name, 'unknown')
        for name in display_stats.SELECTION_FIELDS
    }
    for name in display_stats.IDENTITY_FIELDS:
        params[name] = info.get(name, 'none')
    params.update(counters)
    params['temp_status'] = display_stats.level_name(
        stats.get(display_stats.TEMP_WORST)
    )
    params['fan_status'] = display_stats.level_name(
        stats.get(display_stats.FAN_WORST)
    )
    return {'name': 'display_control', 'params': params}


def _multi_screen_role() -> tuple[bool, bool]:
    """``(is_controller, is_managed)`` for this device.

    Degrades to ``(False, False)`` on any fault, like the asset counts:
    telemetry must never crash the worker.
    """
    try:
        from anthias_server.controller.mode import controller_enabled
        from anthias_server.lib.management import is_managed

        return controller_enabled(), is_managed()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('multi-screen role lookup failed: %s', exc)
        return False, False


def _controller_health_event() -> dict[str, object] | None:
    """Anonymous health counts for the screens this controller manages.

    Built from what the status poll already stored, so it costs no
    request to any screen. Only counts are sent: no screen names,
    addresses, fingerprints or versions. ``None`` on any fault.
    """
    try:
        from django.utils import timezone

        from anthias_server.controller.health import cluster_summary
        from anthias_server.controller.models import Node

        params = cluster_summary(Node.objects.all(), timezone.now())
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug('controller health summary failed: %s', exc)
        return None
    return {'name': 'controller_health', 'params': params}


def _build_payload(
    touch: dict[str, int] | None = None,
    display: tuple[dict[str, str], dict[str, int]] | None = None,
) -> dict[str, object]:
    # GA4 conventions: lowercase snake_case event + param names, boolean
    # values for `is_*` flags. Names are device-neutral now that x86 is
    # a first-class device_type — `device_type` is the board variant
    # (pi4-64, pi5, x86, ...) and `hardware_model` is /proc/cpuinfo's
    # free-text model.
    params: dict[str, object] = {
        # The released CalVer (e.g. '2026.8.0'), which is what the GA4
        # "Version distribution" report reads via its `version_name`
        # dimension. It was never sent — not by this payload and not by
        # the pre-#2798 one either, whose `Pi_Version` was the *hardware*
        # model — so that report showed ~3,700 devices as
        # "(not reported)" and could never have worked.
        #
        # Sourced from get_anthias_release() rather than an env var
        # precisely because env vars are the failure mode here: it reads
        # pyproject.toml's [project].version, which ships inside the
        # image, so it resolves in the celery container with no
        # additional plumbing (verified on the pi5 testbed: returns
        # '2026.7.3' inside anthias-anthias-celery-1).
        #
        # Falls back to 'unknown' rather than '' so the GA4 dimension
        # shows an explicit bucket instead of silently re-joining the
        # "(not reported)" pile if both version sources ever fail.
        'version_name': get_anthias_release() or 'unknown',
        'branch': str(get_git_branch()),
        'commit_short': str(get_git_short_hash()),
        'device_type': os.getenv('DEVICE_TYPE', 'unknown'),
        'hardware_model': parse_cpu_info().get('model', 'unknown'),
        'is_balena': is_balena_app(),
        'resolution': str(settings['resolution']),
        'audio_output': str(settings['audio_output']),
        'tls_enabled': bool(settings['use_ssl']),
    }
    params.update(_get_asset_counts())
    params.update(_touch_setup())
    # Multi-screen adoption: how many devices are controllers, and how
    # many are screens managed by one.
    is_controller, is_managed = _multi_screen_role()
    params['is_controller'] = is_controller
    params['is_managed'] = is_managed
    events: list[dict[str, object]] = [
        {'name': 'device_active', 'params': params}
    ]
    # A controller also reports the health of the screens it manages,
    # as a separate event so device_active stays under GA4's
    # 25-parameter limit.
    if is_controller:
        health_event = _controller_health_event()
        if health_event is not None:
            events.append(health_event)
    touch_event = _touch_activity_event(touch or {})
    if touch_event is not None:
        events.append(touch_event)
    # Display control has its own event, like touch, so device_active
    # stays under GA4's 25-parameter limit.
    display_event = _display_control_event(*(display or ({}, {})))
    if display_event is not None:
        events.append(display_event)
    return {
        'client_id': get_device_id(),
        'events': events,
    }


def send_telemetry() -> bool:
    """
    Emit the GA4 ``device_active`` event for this device, plus a
    ``controller_health`` event when it is a multi-screen controller,
    and ``touch_activity`` / ``display_control`` events when the viewer
    recorded any.
    Rate-limited to once per TELEMETRY_COOLDOWN_TTL via Redis so
    frequent celery restarts don't multiply traffic. Returns True if an
    event was sent.

    (The event was renamed from ``version`` to ``device_active`` in
    #2798; this docstring said ``version`` until it was corrected here.)
    """
    if settings['analytics_opt_out'] or is_ci():
        return False

    if r.get(TELEMETRY_COOLDOWN_KEY) is not None:
        return False

    url = (
        f'{ANALYTICS_URL}'
        f'?measurement_id={ANALYTICS_MEASURE_ID}'
        f'&api_secret={ANALYTICS_API_SECRET}'
    )
    touch = _touch_snapshot()
    display = _display_snapshot()
    try:
        response = requests_post(
            url,
            data=json.dumps(_build_payload(touch, display)),
            headers={'content-type': 'application/json'},
            timeout=ANALYTICS_TIMEOUT,
        )
        # A rejected send (4xx/5xx) is a failed send too: keep the touch
        # counters and leave the cooldown unset so it is retried.
        response.raise_for_status()
    except exceptions.RequestException as exc:
        # Don't set the cooldown — let the next beat tick retry.
        logger.debug('Telemetry POST failed: %s', exc)
        return False

    # Single SET with ex= so the value and its TTL are written
    # atomically — send_telemetry_task now runs under a soft time
    # limit, and a SoftTimeLimitExceeded landing between a separate
    # SET and EXPIRE would leave the cooldown key without a TTL,
    # silencing telemetry permanently.
    r.set(TELEMETRY_COOLDOWN_KEY, '1', ex=TELEMETRY_COOLDOWN_TTL)
    if any(touch.values()):
        try:
            touch_stats.consume(r, touch)
        except Exception as exc:
            logger.debug('touch stats reset failed: %s', exc)
    _, display_counts = display
    if display_counts:
        try:
            display_stats.consume(r, display_counts)
        except Exception as exc:
            logger.debug('display stats reset failed: %s', exc)
    return True
