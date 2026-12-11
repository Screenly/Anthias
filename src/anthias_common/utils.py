import errno
import json
import logging
import os
import random
import re
import string
import warnings
from datetime import datetime, timedelta
from os import getenv, utime
from platform import machine
from time import sleep
from typing import Any
from urllib.parse import urlparse

import certifi
import pytz
import redis
import requests
import sh
import urllib3
from tenacity import (
    RetryError,
    Retrying,
    stop_after_attempt,
    wait_fixed,
)

from anthias_server.settings import settings

logger = logging.getLogger(__name__)

arch = machine()


# Issue #2856 — the four cardinal screen-rotation angles the Settings
# page exposes. Centralised here (rather than re-declared in the v2
# serializer, the form handler, and the two viewer helpers) so the
# allowed set can't drift between read and write paths.
SCREEN_ROTATION_CHOICES: tuple[int, ...] = (0, 90, 180, 270)


def clamp_screen_rotation(value: Any) -> int:
    """Coerce a raw rotation value to one of SCREEN_ROTATION_CHOICES.

    Returns 0 for anything that doesn't parse as an int in the
    cardinal set — defends every read site (env-var composition,
    mpv/VLC CLI args, form save) against a hand-edited conf or
    bypassed serializer that could otherwise inject a hostile string
    into a subprocess argv or QPA option list.
    """
    try:
        rotation = int(value)
    except (TypeError, ValueError):
        return 0
    return rotation if rotation in SCREEN_ROTATION_CHOICES else 0


# Where chunked browser uploads stage their partial file, under the
# asset dir. Shared with the cleanup sweep and the backup filter so the
# name cannot drift from the code writing into it.
#
# It has to be the asset dir, tempting as ~/.anthias looks for
# something never meant to be served: docker-compose.yml.tmpl
# bind-mounts .anthias and anthias_assets separately, and rename(2)
# across two mounts is EXDEV even on one filesystem — the commit would
# become a full copy of a multi-GB file onto an SD card, needing twice
# the free space. views_files closes the fetchability that costs us,
# for this and for the API and import staging files already here.
STAGED_UPLOAD_DIR = '.uploads'

# How long a partial survives without being written to. An abandoned
# upload cannot be resumed, so holding it longer only occupies the
# card, and the hour every other stray file in the asset dir gets
# covers a slow upload still in progress. One swept mid-upload trips
# the offset guard in _stage_upload_chunk: loud, not corrupt.
STAGED_UPLOAD_MAX_AGE_MIN = 60


# Operator-facing message for ENOSPC during an upload — shared by the
# HTML upload toast and the API's 507 response so the wording can't
# drift between surfaces (Sentry ANTHIAS-3K).
DISK_FULL_ERROR = (
    'The device disk is full. Free up space — for example by deleting '
    'unused assets — and try again.'
)


def memory_cache_mib(virtual_memory: Any) -> int:
    """Reclaimable memory in MiB — kernel buffers + page cache + shared.

    psutil's ``used`` already excludes buffers/cache on Linux (it
    matches ``free -m``), so whatever ``total`` has left over once
    ``used`` and ``free`` are taken out is the reclaimable slice.
    Clamped to >= 0 so a kernel that reports the three differently
    still yields sane pie geometry rather than a negative wedge.

    Deliberately NOT ``virtual_memory.buffers``: that field is the
    raw kernel "Buffers" line only, typically a few MiB, and it
    omits the page cache that makes up almost all of this figure.
    The System Info page's "Buffers / cache" row and /api/v2/info's
    ``memory.cache`` both come from here so the two surfaces can't
    drift apart again.
    See https://forums.screenly.io/t/api-memory-discrepancy/6721
    """
    # Annotated rather than inferred: psutil's svmem is untyped, so
    # without these mypy widens the arithmetic to Any and flags the
    # return.
    total: int = virtual_memory.total >> 20
    used: int = virtual_memory.used >> 20
    free: int = virtual_memory.free >> 20
    return max(0, total - used - free)


def is_disk_full(exc: OSError) -> bool:
    """True when ``exc`` is ENOSPC — the device disk is full.

    Upload paths turn this into an actionable operator message
    instead of a 500: a full disk is a device-capacity condition,
    not a code bug (Sentry ANTHIAS-3K).
    """
    return exc.errno == errno.ENOSPC


def string_to_bool(string: Any) -> bool:
    # Direct port of distutils.util.strtobool (removed in Python 3.12)
    # so existing callers keep accepting the same y/yes/t/true/on/1 set.
    value = str(string).strip().lower()
    if value in ('y', 'yes', 't', 'true', 'on', '1'):
        return True
    if value in ('n', 'no', 'f', 'false', 'off', '0'):
        return False
    raise ValueError(f'invalid truth value {string!r}')


def touch(path: str) -> None:
    with open(path, 'a'):
        utime(path, None)


def is_ci() -> bool:
    """
    Returns True when run on CI.
    """
    return string_to_bool(os.getenv('CI', 'false'))


def validate_url(string: str) -> bool:
    """Simple URL verification.
    >>> validate_url("hello")
    False
    >>> validate_url("ftp://example.com")
    False
    >>> validate_url("http://")
    False
    >>> validate_url("http://wireload.net/logo.png")
    True
    >>> validate_url("https://wireload.net/logo.png")
    True
    >>> validate_url("rtsp://camera.local/stream")
    True
    >>> validate_url("rtmp://media.example.com/live")
    False
    """

    checker = urlparse(string)
    # rtmp is intentionally excluded: Qt6's QMediaPlayer (FFmpeg
    # backend) can't open it — see remote_video._STREAM_SCHEMES — so
    # accepting it would only let an operator add a stream that renders
    # black on the screen.
    return bool(checker.scheme in ('http', 'https', 'rtsp') and checker.netloc)


def get_balena_supervisor_api_response(
    method: str,
    action: str,
    *,
    version: str = 'v1',
    **kwargs: Any,
) -> requests.Response:
    """Call the Balena supervisor API.

    Extra kwargs (e.g. ``timeout``, ``allow_redirects``) are forwarded
    to ``requests.get`` / ``requests.post``. Existing callers that
    don't pass any extras are unaffected — the request still goes out
    with no timeout, matching prior behavior.
    """
    response: requests.Response = getattr(requests, method)(
        '{}/{}/{}?apikey={}'.format(
            os.getenv('BALENA_SUPERVISOR_ADDRESS'),
            version,
            action,
            os.getenv('BALENA_SUPERVISOR_API_KEY'),
        ),
        headers={'Content-Type': 'application/json'},
        **kwargs,
    )
    return response


def get_balena_device_info(
    *,
    timeout: float | tuple[float, float] | None = None,
) -> requests.Response:
    """Fetch device info from the Balena supervisor.

    The optional timeout is for callers on a hot path (e.g. the splash
    polling endpoint) that need a bounded wait so a slow supervisor
    doesn't pin a request worker. Default of ``None`` preserves the
    existing unbounded behavior for the long-standing callers.
    """
    return get_balena_supervisor_api_response(
        method='get', action='device', timeout=timeout
    )


def shutdown_via_balena_supervisor(
    *,
    timeout: float | tuple[float, float] | None = None,
) -> requests.Response:
    return get_balena_supervisor_api_response(
        method='post', action='shutdown', timeout=timeout
    )


def reboot_via_balena_supervisor(
    *,
    timeout: float | tuple[float, float] | None = None,
) -> requests.Response:
    return get_balena_supervisor_api_response(
        method='post', action='reboot', timeout=timeout
    )


def get_balena_supervisor_version() -> str:
    response = get_balena_supervisor_api_response(
        method='get', action='version', version='v2'
    )
    if response.ok:
        return str(response.json()['version'])
    else:
        return 'Error getting the Supervisor version'


# Bounded wait for the supervisor lookups in get_node_ip() and
# get_node_mac_address().
_SUPERVISOR_DEVICE_TIMEOUT_S = 3.0


def _balena_device_field(field: str) -> str:
    """Read one field of the supervisor's /v1/device payload.

    System Info and /api/v2/info render these inline, so a supervisor
    that is restarting, refusing connections or returning a malformed
    payload must not turn the whole page into a 500, nor pin a request
    worker indefinitely. Any failure is logged and returns 'Unknown'.
    """
    try:
        r = get_balena_device_info(timeout=_SUPERVISOR_DEVICE_TIMEOUT_S)
        if not r.ok:
            logger.warning(
                'Balena supervisor returned HTTP %s reading %s',
                r.status_code,
                field,
            )
            return 'Unknown'
        payload = r.json()
    except (requests.RequestException, ValueError) as exc:
        # Only the exception class: a requests error's message includes
        # the URL, and the URL carries the supervisor API key.
        logger.warning(
            'Could not read %s from the Balena supervisor: %s',
            field,
            type(exc).__name__,
        )
        return 'Unknown'
    if not isinstance(payload, dict) or field not in payload:
        logger.warning(
            'Balena supervisor device payload (%s) has no %s',
            type(payload).__name__,
            field,
        )
        return 'Unknown'
    return str(payload[field])


def get_node_ip() -> str:
    """
    Returns the node's IP address(es) as a whitespace-separated string,
    or ``'Unable to retrieve IP.'`` / ``'Unknown'`` on failure.

    The container can't see the host's real interfaces (just its veth on
    the docker bridge), so the actual IP lookup happens out-of-process:

    * **Balena:** one API call to the local supervisor.
    * **Bare metal:** the ``anthias-host-agent`` systemd unit runs on the
      host, enumerates real interfaces over rtnetlink, and writes the
      results to Redis. This function publishes ``hostcmd:
      set_ip_addresses`` to trigger a refresh, waits up to ~80s
      (60s ``host_agent_ready`` + 20s ``ip_addresses_ready``) for
      host_agent to populate the cache, then reads ``ip_addresses``.
      When the host agent is not ready after the first wait, it cannot
      publish the addresses either: the publish and the second wait are
      skipped, so the worst case is ~60s. ``host_agent_ready`` is never
      cleared on shutdown, so this only applies when the host agent has
      not been ready since Redis last lost that key; a host agent that
      stopped after becoming ready still costs the 20s second wait.
    """

    if is_balena_app():
        return _balena_device_field('ip_address')
    else:
        r = connect_to_redis()
        max_retries = 60
        retries = 0
        host_agent_ready = True

        while True:
            environment = getenv('ENVIRONMENT', None)
            if environment in ['development', 'test']:
                break

            is_ready = r.get('host_agent_ready') or 'false'

            if json.loads(is_ready):
                break

            if retries >= max_retries:
                logger.info(
                    'host_agent_service is not ready after %d retries: '
                    'the host agent is not running, so the IP addresses '
                    'cannot be refreshed',
                    max_retries,
                )
                host_agent_ready = False
                break

            retries += 1
            sleep(1)

        # Without host agent, nobody would publish the IP addresses: skip
        # the second wait and fall back on the last cached addresses.
        if host_agent_ready:
            r.publish('hostcmd', 'set_ip_addresses')

            try:
                for attempt in Retrying(
                    stop=stop_after_attempt(20),
                    wait=wait_fixed(1),
                ):
                    environment = getenv('ENVIRONMENT', None)
                    if environment in ['development', 'test']:
                        break

                    with attempt:
                        ip_addresses_ready = (
                            r.get('ip_addresses_ready') or 'false'
                        )
                        if json.loads(ip_addresses_ready):
                            break
                        else:
                            raise RuntimeError(
                                'The host agent did not publish the IP addresses.'
                            )
            except RetryError:
                logger.warning(
                    'The host agent did not publish the IP addresses.'
                )

        ip_addresses = r.get('ip_addresses')

        if ip_addresses:
            return ' '.join(json.loads(ip_addresses))

    return 'Unable to retrieve IP.'


_DRM_RES_RE = re.compile(r'^(\d+)x(\d+)')


def _drm_card_resolution(entry_path: str) -> str | None:
    """First active mode on a /sys/class/drm/<card-port> entry, or None."""
    try:
        with open(os.path.join(entry_path, 'status')) as f:
            if f.read().strip() != 'connected':
                return None
        with open(os.path.join(entry_path, 'modes')) as f:
            modes = f.read().strip().splitlines()
    except OSError:
        return None
    if not modes:
        return None
    m = _DRM_RES_RE.match(modes[0])
    return f'{m.group(1)}x{m.group(2)}' if m else None


def _drm_resolution() -> str | None:
    """Walk /sys/class/drm/ for the first connected output's mode."""
    try:
        entries = list(os.scandir('/sys/class/drm'))
    except OSError:
        return None
    for entry in entries:
        if 'card' not in entry.name or '-' not in entry.name:
            continue
        result = _drm_card_resolution(entry.path)
        if result:
            return result
    return None


def _fb_resolution() -> str | None:
    """Plain framebuffer fallback (Pi 1-4 legacy KMS, some embedded)."""
    try:
        with open('/sys/class/graphics/fb0/virtual_size') as f:
            raw = f.read().strip()
    except OSError:
        return None
    if ',' not in raw:
        return None
    try:
        w, h = raw.split(',', 1)
        return f'{int(w)}x{int(h)}'
    except ValueError:
        return None


def detect_screen_resolution() -> str | None:
    """Probe the active display's resolution as 'WIDTHxHEIGHT'.

    Tries Linux KMS first, then the legacy framebuffer interface. Both
    work without an X server, which matches the viewer's Qt direct-
    render setup. Returns None when nothing is reachable so the caller
    can fall back to the operator-configured resolution from settings.
    """
    return _drm_resolution() or _fb_resolution()


def get_node_mac_address() -> str:
    """
    Returns the MAC address.
    """
    if is_balena_app():
        return _balena_device_field('mac_address')

    # MAC_ADDRESS is injected by bin/upgrade_containers.sh on production
    # installs (host MAC of the default-route iface, read from
    # /sys/class/net on the host — the container only sees its own
    # veth on the docker bridge). When that env var isn't set — dev
    # `docker-compose.dev.yml` doesn't define it, and operators running
    # the prebuilt images standalone may miss it too — fall back to
    # detecting whatever MAC is reachable from inside the container.
    # That's the best signal we have without --net=host, and it beats
    # showing 'Unable to retrieve'.
    env_value = os.getenv('MAC_ADDRESS')
    if env_value:
        return env_value
    detected = _detect_local_mac()
    if detected:
        return detected
    return 'Unable to retrieve MAC address.'


_NET_SKIP_PREFIXES = ('lo', 'docker', 'br-', 'veth')
_SYSNET_DIR = '/sys/class/net'


def _read_iface_mac(iface: str) -> str | None:
    """Read /sys/class/net/<iface>/address; skip placeholder zeros."""
    try:
        with open(os.path.join(_SYSNET_DIR, iface, 'address')) as f:
            mac = f.read().strip()
    except OSError:
        return None
    if mac and mac != '00:00:00:00:00:00':
        return mac
    return None


def _default_route_iface() -> str | None:
    """Interface name carrying the default route, or None."""
    try:
        with open('/proc/net/route') as f:
            next(f, None)  # header row
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                iface, destination, _gw, flags_hex = parts[:4]
                # Default route: destination 0.0.0.0 + RTF_UP flag set.
                if destination == '00000000' and (int(flags_hex, 16) & 0x1):
                    return iface
    except OSError:
        pass
    return None


def _first_non_loopback_mac() -> str | None:
    """Fallback when no default route is published — scan ifaces."""
    try:
        candidates = sorted(os.listdir(_SYSNET_DIR))
    except OSError:
        return None
    for iface in candidates:
        if any(iface.startswith(p) for p in _NET_SKIP_PREFIXES):
            continue
        mac = _read_iface_mac(iface)
        if mac:
            return mac
    return None


def _detect_local_mac() -> str | None:
    """Return the MAC of the interface carrying the default route.

    Picking the 'active' interface matches what an operator expects to
    see — the NIC the player reaches the network through — rather than
    the alphabetical first-non-loopback. Falls back to scanning ifaces
    when no default route is published.
    """
    if not os.path.isdir(_SYSNET_DIR):
        return None
    primary = _default_route_iface()
    if primary:
        mac = _read_iface_mac(primary)
        if mac:
            return mac
    return _first_non_loopback_mac()


def get_active_connections(
    bus: Any,
    fields: list[str] | None = None,
) -> list[dict[str, Any]] | None:
    """

    :param bus: pydbus.bus.Bus
    :param fields: list
    :return: list
    """
    if not fields:
        fields = ['Id', 'Uuid', 'Type', 'Devices']

    connections = []

    try:
        nm_proxy = bus.get(
            'org.freedesktop.NetworkManager',
            '/org/freedesktop/NetworkManager',
        )
    except Exception:
        return None

    nm_properties = nm_proxy['org.freedesktop.DBus.Properties']
    active_connections = nm_properties.Get(
        'org.freedesktop.NetworkManager', 'ActiveConnections'
    )
    for active_connection in active_connections:
        active_connection_proxy = bus.get(
            'org.freedesktop.NetworkManager', active_connection
        )
        active_connection_properties = active_connection_proxy[
            'org.freedesktop.DBus.Properties'
        ]

        connection = {}
        for field in fields:
            field_value = active_connection_properties.Get(
                'org.freedesktop.NetworkManager.Connection.Active', field
            )

            if field == 'Devices':
                devices = []
                for device_path in field_value:
                    device_proxy = bus.get(
                        'org.freedesktop.NetworkManager', device_path
                    )
                    device_properties = device_proxy[
                        'org.freedesktop.DBus.Properties'
                    ]
                    devices.append(
                        device_properties.Get(
                            'org.freedesktop.NetworkManager.Device',
                            'Interface',
                        )
                    )
                field_value = devices

            connection.update({field: field_value})
        connections.append(connection)

    return connections


def remove_connection(bus: Any, uuid: str) -> bool:
    """

    :param bus: pydbus.bus.Bus
    :param uuid: string
    :return: boolean
    """
    try:
        nm_proxy = bus.get(
            'org.freedesktop.NetworkManager',
            '/org/freedesktop/NetworkManager/Settings',
        )
    except Exception:
        return False

    nm_settings = nm_proxy['org.freedesktop.NetworkManager.Settings']

    connection_path = nm_settings.GetConnectionByUuid(uuid)
    connection_proxy = bus.get(
        'org.freedesktop.NetworkManager', connection_path
    )
    connection = connection_proxy[
        'org.freedesktop.NetworkManager.Settings.Connection'
    ]
    connection.Delete()

    return True


def get_video_duration(file: str) -> timedelta | None:
    """
    Returns the duration of a video file in timedelta.

    Returns None if ffprobe is not available on the host so callers can
    surface a clean validation error instead of a 500.
    """
    time = None

    try:
        run_player = sh.Command('ffprobe')('-i', file, _err_to_out=True)
    except sh.CommandNotFound:
        logger.warning('ffprobe is not installed; cannot determine duration')
        return None
    except sh.ErrorReturnCode_1 as err:
        raise RuntimeError('Bad video format') from err

    for line in run_player.split('\n'):
        if 'Duration' in line:
            match = re.search(r'[0-9]+:[0-9]+:[0-9]+\.[0-9]+', line)
            if match:
                time_input = match.group()
                time_split = time_input.split(':')
                hours = int(time_split[0])
                minutes = int(time_split[1])
                seconds = float(time_split[2])
                time = timedelta(hours=hours, minutes=minutes, seconds=seconds)
            break

    return time


def handler(obj: Any) -> str:
    # Set timezone as UTC if it's datetime and format as ISO
    if isinstance(obj, datetime):
        with_tz = obj.replace(tzinfo=pytz.utc)
        return with_tz.isoformat()
    else:
        raise TypeError(
            f'Object of type {type(obj)} with value of {obj!r} '
            'is not JSON serializable'
        )


def json_dump(obj: Any) -> str:
    return json.dumps(obj, default=handler)


def url_fails(url: str, verify_ssl: bool | None = None) -> bool:
    """
    If it is streaming

    ``verify_ssl`` controls TLS certificate verification for the HTTP(S)
    reachability probe. ``None`` (the default) reads the device-wide
    ``verify_ssl`` setting, preserving the behaviour of existing
    callers. Callers that know a per-asset override (``Asset.
    skip_ssl_verify``) pass the already-composed effective flag so a
    trusted self-signed host isn't wrongly marked unreachable.
    """
    # Note: no private/LAN-address filtering here. Serving signage from
    # a LAN host (an intranet dashboard, a sibling Docker container, a
    # NAS on 192.168.x.x) is a first-class Anthias use case, so the
    # reachability probe treats private ranges exactly like any other.
    if urlparse(url).scheme in ('rtsp', 'rtmp'):
        # ffprobe ships with ffmpeg, which is already in the base
        # image. Exit code 0 means libavformat could open the stream
        # and read its header; non-zero means it could not. The
        # 15s wall-clock cap mirrors the implicit cap mplayer gave us
        # via `-frames 0` (it would tear down once it had probed the
        # stream) and prevents a stuck RTSP handshake from hanging
        # the API request that called us.
        try:
            sh.Command('ffprobe')(
                '-v',
                'quiet',
                '-show_streams',
                '-i',
                url,
                _timeout=15,
            )
        except sh.CommandNotFound:
            logger.warning(
                'ffprobe is not installed; skipping streaming URL probe'
            )
            return False
        except (sh.TimeoutException, sh.ErrorReturnCode):
            return True
        return False

    """
    Try HEAD and GET for URL availability check.
    """

    verify_flag = settings['verify_ssl'] if verify_ssl is None else verify_ssl
    verify: str | bool
    if verify_flag:
        # Pin verification to the certifi CA bundle so a stale system
        # trust store can't spuriously fail an otherwise-valid origin.
        verify = certifi.where()
    else:
        # verify_ssl is off — the operator has opted into trusting
        # self-signed / untrusted-CA hosts (e.g. an intranet media
        # server). Pass verify=False so requests skips certificate
        # validation; anything else (True, or a certifi bundle path)
        # still validates and would wrongly mark such a host
        # unreachable, defeating the setting. Regressed to `True` in
        # 2019 (commit c1dd61ce); restored here.
        verify = False

    headers = {
        'User-Agent': 'Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/538.15 (KHTML, like Gecko) Version/8.0 Safari/538.15'
    }
    try:
        if not validate_url(url):
            return False

        with warnings.catch_warnings():
            if verify is False:
                # The operator explicitly disabled verification; silence
                # the InsecureRequestWarning urllib3 raises per request so
                # a reachability sweep doesn't spam the logs. Scoped to
                # this block rather than a process-global
                # disable_warnings() so it can't leak to other requests
                # elsewhere in the process — catch_warnings restores the
                # prior filter state on exit.
                warnings.simplefilter(
                    'ignore', urllib3.exceptions.InsecureRequestWarning
                )

            if requests.head(
                url,
                allow_redirects=True,
                headers=headers,
                timeout=10,
                verify=verify,
            ).ok:
                return False

            if requests.get(
                url,
                allow_redirects=True,
                headers=headers,
                timeout=10,
                verify=verify,
            ).ok:
                return False

    except requests.exceptions.RequestException:
        # Any requests-level failure means we could not confirm the URL
        # is reachable, so fall through to the ``True`` (unreachable)
        # verdict rather than letting the exception escape and 500 a
        # caller like asset creation — the probe's contract is a boolean.
        # Covers DNS / refused connections (ConnectionError), TLS
        # handshake / untrusted-cert failures (SSLError, a
        # ConnectionError subclass), slow origins (Timeout), and redirect
        # loops (TooManyRedirects, which ``allow_redirects=True`` can hit
        # and which is *not* a ConnectionError) alike.
        pass

    return True


def template_handle_unicode(value: Any) -> str:
    return str(value)


def is_demo_node() -> bool:
    """
    Check if the environment variable IS_DEMO_NODE is set to 1
    :return: bool
    """
    return string_to_bool(os.getenv('IS_DEMO_NODE', 'false'))


def generate_perfect_paper_password(
    pw_length: int = 10,
    has_symbols: bool = True,
) -> str:
    """
    Generates a password using 64 characters from
    "Perfect Paper Password" system by Steve Gibson

    :param pw_length: int
    :param has_symbols: bool
    :return: string
    """
    ppp_letters = (
        '!#%+23456789:=?@ABCDEFGHJKLMNPRSTUVWXYZabcdefghjkmnopqrstuvwxyz'
    )
    if not has_symbols:
        ppp_letters = ''.join(set(ppp_letters) - set(string.punctuation))
    return ''.join(
        random.SystemRandom().choice(ppp_letters) for _ in range(pw_length)
    )


def connect_to_redis(**overrides: Any) -> 'redis.Redis':
    """Client for the Compose-internal redis.

    ``overrides`` is passed straight through to ``redis.Redis`` so a
    caller with different timing needs can widen the defaults without
    restating where redis lives. Almost nobody should: redis-py's
    defaults (``socket_timeout=5``, ``Retry(retries=10)``) suit the
    short GET/SET round trips that make up nearly every call site
    here. A *blocking* command is the exception — see
    ``lib.system_logs._reply_connection`` — because a 5s socket read
    cannot carry a 30s BLPOP.
    """
    return redis.Redis(
        host='redis',
        decode_responses=True,
        port=6379,
        db=0,
        **overrides,
    )


def is_docker() -> bool:
    return os.path.isfile('/.dockerenv')


def is_balena_app() -> bool:
    """
    Checks the application is running on Balena Cloud
    :return: bool
    """
    return bool(getenv('BALENA', ''))
